"""Unit and integration tests for the Hermes `hands` remote plugin and session manager."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from hakimi.bot_server import assemble_chat_input
from hakimi.life_engine import LifeEngine
from hakimi.models import Message
from hakimi.outbound_actions import ChatActionTrigger
from hakimi.plugin_bus.protocol import (
    _LEGACY_KV_VALUE_BYTES,
    _MAX_KV_VALUE_BYTES,
    _SCOPED_ACTION_PREFIX_OWNERS,
    _build_action_args_model,
)
from hakimi.plugin_bus.proxy import RemoteModuleProxy
from hakimi.routing import RouteDecision
from hakimi.service import Service
from hakimi_plugin_sdk import PluginRpcError
from plugins.hands import (
    HandsPlugin,
    HandsSessionStore,
    HermesApiClient,
    HermesChatResult,
    HermesClientError,
    detect_sensitive_goal,
)
from plugins.hands.hermes_client import validate_hermes_base_url
from plugins.hands.plugin_main import (
    CLOSE_TASK_ACTION_SCHEMA,
    DISPATCH_ACTION_SCHEMA,
    STATE_KV_KEY,
)
from plugins.hands.radar import MAX_RADAR_KV_BYTES, STATE_RADAR_KV_KEY, TopicRadarStore
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_phase2_hotplug_plugins import _BiPipe, _wait_until
from tests.test_planning_journal import setup_model
from tests.test_proactive_dm import dm as dm


def test_validate_hermes_base_url_and_sensitive_goal_filter() -> None:
    assert validate_hermes_base_url("http://hermes-agent:8642/") == "http://hermes-agent:8642"
    assert validate_hermes_base_url("https://hermes.local:8443") == "https://hermes.local:8443"

    for bad in ("", "ftp://hermes:8642", "http://user:pass@hermes:8642", "http://hermes:8642?x=1"):
        with pytest.raises(HermesClientError):
            validate_hermes_base_url(bad)

    assert detect_sensitive_goal("调研一下 ArXiv 上最近的 3D camera blocking 论文") is None
    assert detect_sensitive_goal("用这个 key AIzaSyD1234567890abcdef1234567890") == "google_api_key"
    assert detect_sensitive_goal("sk-proj-1234567890abcdef1234567890") == "openai_like_key"
    assert detect_sensitive_goal("-----BEGIN OPENSSH PRIVATE KEY-----") == "private_key"
    assert detect_sensitive_goal("SESSDATA=abc123456") == "cookie_or_env_secret"


@pytest.mark.asyncio
async def test_hermes_api_client_lifecycle_and_error_redaction() -> None:
    secret = "super_secret_hermes_key_1234567890"
    seen: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {secret}"
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "hermes-agent"}]})
        if request.url.path == "/api/sessions" and request.method == "POST":
            return httpx.Response(
                201, json={"object": "hermes.session", "session": {"id": "sess_1"}}
            )
        if request.url.path == "/api/sessions/sess_1/model":
            return httpx.Response(200, json={"ok": True, "model": body["model"]})
        if request.url.path == "/api/sessions/sess_1/chat":
            return httpx.Response(
                200,
                json={
                    "object": "hermes.session.chat.completion",
                    "status": "completed",
                    "session_id": "sess_1",
                    "message": {"role": "assistant", "content": f"完成！回显测试 {secret}"},
                    "runtime": {"model": "gemini-4-hydrogen", "provider": "google-ai-ultra"},
                },
            )
        if request.url.path == "/api/sessions/sess_1/fork":
            return httpx.Response(201, json={"session": {"id": "sess_fork_2"}})
        if request.url.path == "/api/sessions/sess_1" and request.method == "PATCH":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/api/sessions/sess_1" and request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        if request.url.path == "/api/sessions/missing/chat":
            return httpx.Response(404, json={"error": {"message": f"missing {secret}"}})
        if request.url.path == "/api/sessions/busy/chat":
            return httpx.Response(429, json={"error": {"message": "too many requests"}})
        return httpx.Response(500, json={"error": "unexpected"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = HermesApiClient(base_url="http://hermes-agent:8642", api_key=secret, http=http)
        assert await client.health_check() is True
        sid = await client.create_session(title="test", system_prompt="sys")
        assert sid == "sess_1"
        await client.lock_model(sid, model="gemini-4-hydrogen")
        res = await client.chat(sid, "hello")
        assert res.session_id == "sess_1"
        assert secret not in res.content
        assert "[REDACTED]" in res.content
        forked = await client.fork_session(sid, title="branch")
        assert forked == "sess_fork_2"
        assert await client.archive_session(sid) is True
        assert await client.delete_session(sid) is True

        with pytest.raises(HermesClientError) as exc_404:
            await client.chat("missing", "hi")
        assert exc_404.value.code == "hermes_session_not_found"
        assert secret not in exc_404.value.detail

        with pytest.raises(HermesClientError) as exc_429:
            await client.chat("busy", "hi")
        assert exc_429.value.code == "hermes_busy"


def test_session_store_ttl_lru_orphan_healing_and_compact_context() -> None:
    store = HandsSessionStore(task_ttl_seconds=3600.0, max_active_tasks=2, max_turns_per_session=3)
    now = 1_700_000_000.0
    store.register_task(
        task_id="h_old",
        title="旧工单",
        hermes_session_id="s_old",
        model_tier="standard",
        model="gemini-4-hydrogen",
        now=now - 4000.0,
        status="idle",
    )
    store.register_task(
        task_id="h_run",
        title="运行中工单",
        hermes_session_id="s_run",
        model_tier="deep",
        model="gemini-4-neon",
        now=now - 100.0,
        status="running",
    )
    store.register_task(
        task_id="h_mid",
        title="普通工单",
        hermes_session_id="s_mid",
        model_tier="fast",
        model="gemini-3.5-flash-lite",
        now=now - 200.0,
        status="idle",
    )
    store.register_task(
        task_id="h_new",
        title="最新工单",
        hermes_session_id="s_new",
        model_tier="standard",
        model="gemini-4-hydrogen",
        now=now - 10.0,
        status="idle",
    )

    evicted = store.expire_and_prune(now)
    evicted_ids = {tid for tid, _ in evicted}
    # h_old expired; h_mid evicted by LRU; h_run protected while running; h_new kept.
    assert evicted_ids == {"h_old", "h_mid"}
    assert set(store.active_tasks) == {"h_run", "h_new"}

    # Persist & reload heals orphaned "running" status to "idle".
    exported = store.export_dict()
    reloaded = HandsSessionStore(
        task_ttl_seconds=3600.0, max_active_tasks=2, max_turns_per_session=3
    )
    reloaded.load_from_dict(exported)
    assert reloaded.active_tasks["h_run"].status == "idle"
    ctx = reloaded.active_context_payload(now=now)
    assert len(ctx["active_hands_tasks"]) == 2
    assert {item["id"] for item in ctx["active_hands_tasks"]} == {"h_run", "h_new"}


class _FakeHermesClient:
    """In-memory fake of HermesApiClient recording all lifecycle calls."""

    def __init__(self) -> None:
        self.seq = 0
        self.created: list[dict[str, Any]] = []
        self.locked: list[tuple[str, str, str]] = []
        self.forked: list[tuple[str, str]] = []
        self.chats: list[tuple[str, str, str | None]] = []
        self.archived: list[str] = []
        self.deleted: list[str] = []
        self.fail_once_404_for: set[str] = set()
        self.next_error: HermesClientError | None = None

    async def aclose(self) -> None:
        return None

    async def health_check(self) -> bool:
        return True

    async def create_session(
        self, *, title: str = "", system_prompt: str = "", session_id: str | None = None
    ) -> str:
        self.seq += 1
        sid = session_id or f"hs_{self.seq}"
        self.created.append({"sid": sid, "title": title, "system_prompt": system_prompt})
        return sid

    async def lock_model(
        self, session_id: str, *, model: str, provider: str = "google-ai-ultra"
    ) -> dict[str, Any]:
        self.locked.append((session_id, model, provider))
        return {"model": model, "provider": provider}

    async def fork_session(self, source_session_id: str, *, title: str = "") -> str:
        self.seq += 1
        sid = f"hs_fork_{self.seq}"
        self.forked.append((source_session_id, sid))
        return sid

    async def chat(
        self,
        session_id: str,
        message: str,
        *,
        model: str | None = None,
        provider: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> HermesChatResult:
        if self.next_error is not None:
            err = self.next_error
            self.next_error = None
            raise err
        if session_id in self.fail_once_404_for:
            self.fail_once_404_for.remove(session_id)
            raise HermesClientError("hermes_session_not_found", "gone")
        self.chats.append((session_id, message, model))
        if "交接摘要" in message:
            return HermesChatResult(
                session_id=session_id,
                content="已写入 handoff.md：前序调研确认了 3 个关键基准与代码库链接。",
                model=model or "gemini-4-hydrogen",
                provider=provider or "google-ai-ultra",
            )
        return HermesChatResult(
            session_id=session_id,
            content=f"【结论摘要】已完成：{message[:40]}",
            model=model or "gemini-4-hydrogen",
            provider=provider or "google-ai-ultra",
        )

    async def archive_session(self, session_id: str) -> bool:
        self.archived.append(session_id)
        return True

    async def delete_session(self, session_id: str) -> bool:
        self.deleted.append(session_id)
        return True


def _make_plugin_with_fakes(
    *,
    max_turns_per_session: int = 15,
    max_concurrent_tasks: int = 2,
) -> tuple[HandsPlugin, _FakeHermesClient, dict[str, Any], list[dict[str, Any]]]:
    fake_hermes = _FakeHermesClient()
    kv_store: dict[str, Any] = {}
    emitted: list[dict[str, Any]] = []

    plugin = HandsPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        token="test-token-123456",
        hermes_client=fake_hermes,  # type: ignore[arg-type]
        max_turns_per_session=max_turns_per_session,
        max_concurrent_tasks=max_concurrent_tasks,
    )
    plugin.client._connected = True  # noqa: SLF001
    plugin.client._ws = object()  # noqa: SLF001
    plugin.client.state_get = AsyncMock(side_effect=lambda k: kv_store.get(k))  # type: ignore[method-assign]
    plugin.client.state_set = AsyncMock(side_effect=lambda k, v: kv_store.__setitem__(k, v))  # type: ignore[method-assign]
    plugin.client.push_status = AsyncMock()  # type: ignore[method-assign]
    plugin.client.report_activity = AsyncMock()  # type: ignore[method-assign]

    async def _capture_event(event_type: str, payload: dict[str, Any], **kwargs: Any) -> None:
        emitted.append({"event_type": event_type, "payload": payload, **kwargs})

    plugin.client.emit_world_event = AsyncMock(side_effect=_capture_event)  # type: ignore[method-assign]
    return plugin, fake_hermes, kv_store, emitted


async def _wait_bg(plugin: HandsPlugin) -> None:
    tasks = list(plugin._bg_tasks.values())  # noqa: SLF001
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@asynccontextmanager
async def _connected_hands(
    dm, token, hermes, *, capacity=5, wait_loaded=True, forward_events=False
):
    pipe = _BiPipe(dm.service.plugin_bus, "hands")
    plugin = HandsPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        token=token,
        hermes_client=hermes,
        max_active_tasks=capacity,
        clock=dm.clock,
    )
    plugin.client._connect_factory = pipe.connect_factory
    if not forward_events:
        plugin.client.emit_world_event = AsyncMock()
    await plugin.start()
    try:
        assert await plugin.client.wait_connected(timeout=2)
        if wait_loaded:
            await _wait_until(lambda: plugin._state_loaded)
        yield plugin
    finally:
        await plugin.close()
        await pipe.shutdown()


@pytest.mark.sqlite_durable
async def test_hands_dispatch_and_subscribe_during_cold_start_keep_both_registries(dm):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()

    async def send(action, name, **args):
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name=action,
                arguments_json=json.dumps({"title": name, "goal": "跟踪动态", **args}),
            ),
            context_message=dm.target(),
        )

    for name in ("first", "second"):
        # As soon as the host mounts the proxy, the owner can send both actions.
        async with _connected_hands(dm, token, hermes, wait_loaded=name == "first") as plugin:
            await asyncio.gather(
                send("hands.dispatch", name, mode="task"),
                send("hands.subscribe_topic", name, topic_key=name),
            )
            await _wait_bg(plugin)

    async with _connected_hands(dm, token, hermes) as restored:
        tasks = restored.store.ordered_active_tasks()
        assert {t.title for t in tasks} == {"first", "second"}
        assert all(t.hermes_session_id and t.reply_scope == "owner:20000" for t in tasks)
        assert restored.store.run_seq == 2
        assert set(restored.radar.topics) == {"first", "second"}
        assert all(t.reply_scope == "owner:20000" for t in restored.radar.ordered_topics())


async def test_hands_rpc_waits_for_the_second_key_without_loading_twice():
    plugin, hermes, kv, _ = _make_plugin_with_fakes()
    reading, release, dispatching = asyncio.Event(), asyncio.Event(), asyncio.Event()
    kv[STATE_KV_KEY] = {"version": 1, "run_seq": 7, "active_tasks": [], "topics": []}

    async def read(key):
        if key == STATE_RADAR_KV_KEY:
            reading.set()
            await release.wait()
        return kv.get(key)

    async def dispatch():
        dispatching.set()
        return await plugin._handle_dispatch_action({"arguments": {"goal": "研究新任务"}})

    plugin.client.state_get.side_effect = read
    try:
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            group.create_task(plugin._on_connect())
            await reading.wait()
            request = group.create_task(dispatch())
            await dispatching.wait()
            assert not request.done() and not plugin._state_loaded
            assert not hermes.created and not plugin.store.active_tasks
            plugin.client.state_set.assert_not_awaited()
            release.set()
        await _wait_bg(plugin)
        assert request.result()["status"] == "done"
        assert plugin.client.state_get.await_count == 2
        assert kv[STATE_KV_KEY]["run_seq"] == 8
    finally:
        await plugin.stop()


@pytest.mark.sqlite_durable
async def test_offline_task_and_radar_complete_then_reconnect_and_cold_start(dm):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    plugin = HandsPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin", token=token, hermes_client=hermes, clock=dm.clock
    )
    pipes = []
    reconnect, finish = asyncio.Event(), asyncio.Event()
    started = []
    chat = hermes.chat

    async def connect(url, headers):
        if pipes:
            await reconnect.wait()
        pipe = _BiPipe(bus, "hands")
        pipes.append(pipe)
        return pipe.connect_factory(url, headers)

    async def delayed(sid, *args, **kwargs):
        started.append(sid)
        await finish.wait()
        return await chat(sid, *args, **kwargs)

    hermes.chat = delayed
    plugin.client._connect_factory = connect
    plugin.client.config.reconnect_min = plugin.client.config.reconnect_max = 0.05
    send = AsyncMock(wraps=plugin.client.emit_world_event)
    plugin.client.emit_world_event = send
    await plugin.start()
    try:
        await _wait_until(lambda: plugin._state_loaded)
        setup_model(
            dm,
            intents=[
                {
                    "action_name": "hands.subscribe_topic",
                    "arguments_json": json.dumps(
                        {"topic_key": "research", "goal": "看看新论文", "run_immediately": True}
                    ),
                    "target_scope": "",
                    "intent_note": "跟进动态",
                    "delay_minutes": 10,
                }
            ],
        )
        assert (await svc.life_engine.trigger_plan_once())["intents_enqueued"] == 1
        dm.time[0] += 660
        assert (await svc.life_engine.tick_gatekeeper_once(now=dm.clock()))["executed"] == 1
        await svc._run_owner_chat_action(
            ChatActionTrigger(action_name="hands.dispatch", arguments_json='{"goal":"核对资料"}'),
            context_message=dm.target(),
        )
        await _wait_until(lambda: len(started) == 2)
        await pipes[0].shutdown()
        await _wait_until(lambda: not plugin.client.connected)
        finish.set()
        await _wait_bg(plugin)
        send.assert_not_awaited()
        (task,) = plugin.store.ordered_active_tasks()
        assert task.turns == 1
        sub = plugin.radar.topics["research"]
        assert sub.run_count == 1 and sub.last_content_hash

        svc.life_engine.wakeup.clear()
        reconnect.set()
        assert await plugin.client.wait_connected(timeout=3)
        await asyncio.wait_for(svc.life_engine.wakeup.wait(), timeout=3)
        assert (await plugin.client.state_get(STATE_KV_KEY)) == plugin.store.export_dict()
        assert (await plugin.client.state_get(STATE_RADAR_KV_KEY)) == plugin.radar.export_dict()
        # The planner has a private dedupe key. No owner result, report, recap
        # or attachments may be replayed to a potentially different account.
        send.assert_awaited_once()
        assert send.await_args.kwargs["business_key"] == "hands:topic:research:1"
        assert not {"owner_recap", "report_text"} & send.await_args.kwargs.keys()
        (memo,) = await svc.event_ledger.read(include_owner_private=True, now=dm.clock())
        assert memo.visibility == "owner_private" and memo.target_module == "planner"
        assert memo.event_type == "hands_topic_updated"
        assert not await svc.event_ledger.read(now=dm.clock())
        assert not await dm.store.one("SELECT 1 FROM global_events WHERE source_module='hands'")
    finally:
        await plugin.close()
        for pipe in pipes:
            await pipe.shutdown()

    async with _connected_hands(dm, token, hermes) as restored:
        assert restored.store.active_tasks[task.task_id].to_dict() == task.to_dict()
        assert restored.radar.topics["research"].to_kv_dict() == sub.to_kv_dict()
        assert len(restored.store.recent_completed) == 2
        restored.client.emit_world_event.assert_not_awaited()


async def test_hands_late_save_cannot_overwrite_newer_task_state():
    plugin, _, kv, _ = _make_plugin_with_fakes()
    await plugin._ensure_state_loaded()
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(key, value):
        if value["run_seq"] == 1:
            started.set()
            await release.wait()
        kv[key] = value

    plugin.client.state_set.side_effect = delayed
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        plugin.store.next_run_seq()
        group.create_task(plugin._persist_state())
        await started.wait()
        plugin.store.next_run_seq()
        group.create_task(plugin._persist_state())
        release.set()
    assert kv[STATE_KV_KEY]["run_seq"] == 2


async def test_hands_reconnect_respects_a_different_writers_newer_snapshot():
    plugin, _, kv, _ = _make_plugin_with_fakes()
    await plugin._ensure_state_loaded()
    plugin.client._connected = False
    plugin.store.next_run_seq()
    await plugin._persist_state()
    kv[STATE_KV_KEY] = {"version": 1, "run_seq": 9, "active_tasks": [], "topics": []}
    plugin.client._connected = True
    plugin.client.welcome_payload = {"enabled": True}
    await plugin._ensure_state_loaded()
    assert plugin.store.run_seq == kv[STATE_KV_KEY]["run_seq"] == 9
    plugin.client.state_set.assert_not_awaited()


async def test_hands_lost_save_ack_keeps_later_offline_changes():
    plugin, _, kv, _ = _make_plugin_with_fakes()
    await plugin._ensure_state_loaded()

    async def committed(key, value):
        kv[key] = value
        raise PluginRpcError("plugin_disconnected")

    plugin.client.state_set.side_effect = committed
    plugin.store.next_run_seq()
    await plugin._persist_state()
    plugin.client._connected = False
    plugin.store.next_run_seq()
    await plugin._persist_state()
    assert kv[STATE_KV_KEY]["run_seq"] == 1
    plugin.client.state_set.side_effect = kv.__setitem__
    plugin.client._connected = True
    plugin.client.welcome_payload = {"enabled": True}
    await plugin._ensure_state_loaded()
    assert plugin.store.run_seq == kv[STATE_KV_KEY]["run_seq"] == 2
    assert not plugin._dirty and not plugin._unconfirmed


@pytest.mark.parametrize("ref", [None, "resume_task_id", "fork_from_task_id"])
@pytest.mark.parametrize(
    "interruption",
    [
        "cancel",
        "disconnect",
        "lost_ack",
        "send_failed",
        "ack_timeout",
        "closed_after_save",
    ],
)
async def test_hands_disconnect_before_background_handoff_allows_retry(ref, interruption):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    context = {"origin": "owner_chat", "reply_scope": "owner:20000"}
    first = await plugin._handle_dispatch_action({**context, "arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = first["details"]["task_id"]
    before = plugin.store.export_dict()
    args = {"goal": "补充调研", "model_tier": "deep"}
    if ref:
        args[ref] = tid

    async def interrupt(key, value):
        assert any(row["status"] == "running" for row in value["active_tasks"])
        if interruption in {"lost_ack", "ack_timeout", "closed_after_save"}:
            kv[key] = value
        # A failed writer or a response timeout may precede reader teardown.
        if interruption in {"send_failed", "ack_timeout"}:
            code = "plugin_disconnected" if interruption == "send_failed" else "plugin_rpc_timeout"
            raise PluginRpcError(code)
        # The SDK cancels pending action.run handlers when the socket drops.
        if interruption != "cancel":
            plugin.client._connected = False
        if interruption == "closed_after_save":
            return
        raise asyncio.CancelledError

    plugin.client.state_set.reset_mock()
    plugin.client.state_set.side_effect = interrupt
    interrupted = interruption in {"send_failed", "ack_timeout", "closed_after_save"}
    with pytest.raises(PluginRpcError if interrupted else asyncio.CancelledError):
        await plugin._handle_dispatch_action({**context, "arguments": args})
    plugin.client.state_set.assert_awaited_once()
    assert not plugin._pending_dispatches and not plugin._bg_tasks
    assert len(hermes.chats) == len(events) == 1
    plugin.client.state_set.side_effect = kv.__setitem__
    if interruption == "cancel":
        await plugin._flush_state()
    else:
        plugin.client._connected = True
        plugin.client.welcome_payload = {"enabled": True}
        await plugin._ensure_state_loaded()
    assert kv[STATE_KV_KEY] == plugin.store.export_dict() == {**before, "run_seq": 2}

    retry = await plugin._handle_dispatch_action({**context, "arguments": args})
    await _wait_bg(plugin)
    assert retry["status"] == "done"
    assert len(hermes.chats) == len(events) == 2
    assert (retry["details"]["task_id"] == tid) is (ref == "resume_task_id")
    assert bool(hermes.forked) is (ref == "fork_from_task_id")
    assert kv[STATE_KV_KEY]["run_seq"] == 3


async def test_owner_receives_retry_notice_only_for_confirmed_hands_rejections(dm, monkeypatch):
    from hakimi.security import Rejected

    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    message = dm.target()
    epoch = (await svc.sessions.snapshot(message))["epoch"]
    notify = AsyncMock()
    monkeypatch.setattr(svc.store, "enqueue_reply", notify)

    async def dispatch(goal="核对资料"):
        notify.reset_mock()
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="hands.dispatch", arguments_json=json.dumps({"goal": goal})
            ),
            context_message=message,
            reply_epoch=epoch,
        )

    async with _connected_hands(dm, token, hermes) as plugin:
        # The SDK is still able to return an explicit pre-launch rejection.
        state = AsyncMock(side_effect=PluginRpcError("plugin_rpc_timeout"))
        monkeypatch.setattr(plugin.client, "state_set", state)
        await dispatch()
        state.assert_awaited_once()
        notify.assert_awaited_once()
        assert notify.await_args.args[1] == message
        assert "稍后再试" in notify.await_args.args[2]
        assert notify.await_args.kwargs["session_epoch"] == epoch
        await dispatch("调查 密码：SYNTHETIC-ABC")
        notify.assert_awaited_once()
        assert "凭证" in notify.await_args.args[2] and "SYNTHETIC" not in str(notify.await_args)
        assert not hermes.chats

        # A timeout waiting for action.run itself proves nothing about dispatch.
        rpc = AsyncMock(return_value={"ok": False, "error": "attachment_bind_failed"})
        monkeypatch.setattr(bus, "_rpc", rpc)
        await dispatch()
        notify.assert_awaited_once()
        assert "重新上传" in notify.await_args.args[2]
        rpc.reset_mock()
        rpc.side_effect = Rejected("plugin_rpc_timeout")
        await dispatch()
        rpc.assert_awaited_once()
        notify.assert_not_awaited()


async def test_owner_radar_reports_invalid_schedule_running_and_cooldown(dm, monkeypatch):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    message = dm.target()
    epoch = (await svc.sessions.snapshot(message))["epoch"]
    notify = AsyncMock()
    monkeypatch.setattr(svc.store, "enqueue_reply", notify)
    started, release = asyncio.Event(), asyncio.Event()

    async def fail(*args, **kwargs):
        started.set()
        await release.wait()
        raise HermesClientError("hermes_busy")

    hermes.chat = AsyncMock(side_effect=fail)

    async def trigger(action="run_topic", **args):
        notify.reset_mock()
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name=f"hands.{action}",
                arguments_json=json.dumps({"topic_key": "papers", **args}),
            ),
            context_message=message,
            reply_epoch=epoch,
        )

    async with _connected_hands(dm, token, hermes) as plugin:
        await trigger(
            "subscribe_topic", goal="论文进展", schedule_kind="interval", interval_minutes=30
        )
        notify.assert_awaited_once()
        assert "60" in notify.await_args.args[2] and not plugin.radar.topics
        await plugin._rpc_topics_upsert(
            {"topic_key": "papers", "goal": "论文进展", "reply_scope": "owner:20000"}
        )
        await trigger()
        notify.assert_not_awaited()
        try:
            await asyncio.wait_for(started.wait(), 2)
            await trigger()
            notify.assert_awaited_once()
            assert "正在巡查" in notify.await_args.args[2]
            await trigger("subscribe_topic", goal="论文进展", run_time="11:09")
            notify.assert_awaited_once()
            assert "已保存" in notify.await_args.args[2] and "旧巡查" in notify.await_args.args[2]
            assert "未入队" not in notify.await_args.args[2]
            (topic,) = (await plugin._rpc_tasks_list({}))["radar_topics"]
            assert not topic["running"] and topic["previous_run_active"]
            await trigger()
            notify.assert_awaited_once()
            notice = notify.await_args.args[2]
            assert "旧巡查" in notice and "未入队" in notice and "稍后" in notice
            assert "正在巡查" not in notice
            await trigger("subscribe_topic", goal="调整论文范围", run_immediately=True)
            notify.assert_awaited_once()
            notice = notify.await_args.args[2]
            assert "已保存" in notice and "未入队" in notice and "旧" in notice
            assert "调整论文范围" not in notice
            assert plugin.radar.topics["papers"].goal == "调整论文范围"
        finally:
            release.set()
            await _wait_bg(plugin)
        assert plugin.radar.topics["papers"].last_status == "never"
        (topic,) = (await plugin._rpc_tasks_list({}))["radar_topics"]
        assert not topic["running"] and not topic.get("previous_run_active")
        await trigger("subscribe_topic", goal="论文进展", run_immediately=False)
        notify.assert_not_awaited()
        await trigger("subscribe_topic", goal="论文进展", run_immediately=True)
        notify.assert_awaited_once()
        assert "已保存" in notify.await_args.args[2] and "两分钟" in notify.await_args.args[2]
        await trigger()
        notify.assert_awaited_once()
        assert "两分钟" in notify.await_args.args[2]
        hermes.chat.assert_awaited_once()


async def test_hands_attachment_bind_error_preserves_concurrent_completion(monkeypatch):
    plugin, _, kv, events = _make_plugin_with_fakes()
    reserved, release = asyncio.Event(), asyncio.Event()
    save = plugin._persist_state

    async def pause_first_save():
        await save()
        if not reserved.is_set():
            reserved.set()
            await release.wait()

    def fail_bind(*args, **kwargs):
        raise OSError("attachment unavailable")

    async def dispatch_with_attachment():
        with pytest.raises(OSError, match="attachment unavailable"):
            await plugin._handle_dispatch_action(
                {"arguments": {"goal": "附件调研"}, "staged_attachments": {"batch_id": "batch"}}
            )

    monkeypatch.setattr(plugin, "_persist_state", pause_first_save)
    monkeypatch.setattr(plugin.exchange, "bind_staging_to_task", fail_bind)
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(dispatch_with_attachment())
        await reserved.wait()
        other = await plugin._handle_dispatch_action({"arguments": {"goal": "并行调研"}})
        await _wait_bg(plugin)
        release.set()
    assert not plugin._pending_dispatches and not plugin._bg_tasks
    assert kv[STATE_KV_KEY] == plugin.store.export_dict()
    assert plugin.store.run_seq == 2 and len(events) == 1
    (completed,) = plugin.store.ordered_active_tasks()
    assert completed.task_id == other["details"]["task_id"] and completed.status == "idle"
    assert plugin.store.recent_completed[0].task_id == completed.task_id


@pytest.mark.parametrize("change", ["none", "disable", "recall", "quote", "clear"])
async def test_owner_action_revoked_while_waiting_for_hands_socket(dm, message, change):
    svc = dm.service
    svc.plugin_bus.clock = dm.clock
    token, _ = await svc.plugin_bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    async with asyncio.timeout(6), _connected_hands(dm, token, hermes) as plugin:
        session = svc.plugin_bus._sessions["hands"]
        msg = message.model_copy(
            update={"event_id": "95", "reply_ids": ["94"], "text": "查一下今天论文"}
        )
        epoch = await svc.sessions.current_epoch(msg)
        async with asyncio.TaskGroup() as tasks, session.send_lock:
            tasks.create_task(
                svc._run_owner_chat_action(
                    ChatActionTrigger(
                        action_name="hands.dispatch", arguments_json='{"goal":"查一下今天论文"}'
                    ),
                    context_message=msg,
                    context_members=[msg],
                    reply_epoch=epoch,
                )
            )
            await _wait_until(
                lambda: any(
                    p.method == "action.run" and not p.dispatched for p in session.pending.values()
                )
            )
            if change == "disable":
                await svc.life_engine.set_module_enabled(
                    svc.modules.chat_platforms[msg.platform], False
                )
            elif change == "clear":
                await svc.sessions.clear(msg)
                assert await svc.sessions.current_epoch(msg) != epoch
            elif change in {"recall", "quote"}:
                event = {
                    "post_type": "notice",
                    "notice_type": "friend_recall",
                    "self_id": msg.bot_id,
                    "user_id": msg.user_id,
                    "message_id": "94" if change == "quote" else msg.event_id,
                    "time": time.time(),
                }
                assert await svc.accept_event(event) == "recalled"
                assert await svc.recalled([msg])
        await _wait_bg(plugin)
        assert len(hermes.created) == len(hermes.chats) == int(change == "none")
        assert not session.pending


@pytest.mark.parametrize(
    "change", ["none", "reenable", "inline_recall", "chunk_recall", "mid_chunk_recall", "chunk_ok"]
)
async def test_hands_rechecks_authority_after_attachment_download(
    dm, message, tmp_path, monkeypatch, change
):
    from hakimi.models import FileRef
    from plugins.hands.exchange import HandsExchange

    svc = dm.service
    svc.plugin_bus.clock = dm.clock
    token, _ = await svc.plugin_bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    entered, release = asyncio.Event(), asyncio.Event()
    first_chunk, resume = asyncio.Event(), asyncio.Event()
    chunked = "chunk" in change
    sent = []

    async def download(*args, **kwargs):
        entered.set()
        await release.wait()
        return b"abcxyz" * (100000 if chunked else 1), "sample.csv"

    monkeypatch.setattr(svc.files, "read_raw_attachment", download)
    hermes = _FakeHermesClient()
    async with asyncio.timeout(6), _connected_hands(dm, token, hermes) as plugin:
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        plugin.exchange = HandsExchange(inbox_dir=str(inbox), outbox_dir="")
        proxy = svc.modules.get("hands")
        session = svc.plugin_bus._sessions["hands"]
        send = session.send

        async def record(frame):
            method = json.loads(frame).get("method")
            sent.append(method)
            await send(frame)
            if method == "blob.put" and change == "mid_chunk_recall":
                first_chunk.set()
                await resume.wait()

        monkeypatch.setattr(session, "send", record)
        msg = message.model_copy(
            update={
                "event_id": "95",
                "files": [FileRef(name="sample.csv", file_id="sample")],
                "text": "请核对附件",
                "created_at": dm.clock(),
            }
        )

        async def recall():
            event = {
                "post_type": "notice",
                "notice_type": "friend_recall",
                "self_id": msg.bot_id,
                "user_id": msg.user_id,
                "message_id": msg.event_id,
                "time": time.time(),
            }
            assert await svc.accept_event(event) == "recalled"
            assert await svc.recalled([msg])

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(
                svc._run_owner_chat_action(
                    ChatActionTrigger(
                        action_name="hands.dispatch", arguments_json='{"goal":"请核对附件"}'
                    ),
                    context_message=msg,
                    context_members=[msg],
                )
            )
            await entered.wait()
            assert not hermes.created
            if change == "reenable":
                await svc.life_engine.set_module_enabled(proxy, False)
                await _wait_until(lambda: not plugin.client.module_enabled)
                await svc.life_engine.set_module_enabled(proxy, True)
                await _wait_until(lambda: plugin.client.module_enabled)
            elif change in {"inline_recall", "chunk_recall"}:
                method = "blob.put" if chunked else "attachments.stage"
                async with session.send_lock:
                    release.set()
                    await _wait_until(
                        lambda: any(
                            p.method == method and not p.dispatched
                            for p in session.pending.values()
                        )
                    )
                    await recall()
            elif change == "mid_chunk_recall":
                release.set()
                await first_chunk.wait()
                await recall()
                resume.set()
            release.set()
        await _wait_bg(plugin)
        ok = change in {"none", "chunk_ok"}
        assert len(hermes.chats) == int(ok)
        if not ok:
            assert not list(inbox.rglob("sample.csv"))
            assert "attachments.stage" not in sent
            assert sent.count("blob.put") == int(change == "mid_chunk_recall")
            if change == "mid_chunk_recall":
                assert "blob.release" in sent
        elif chunked:
            assert sent.count("blob.put") > 1 and "attachments.stage" in sent


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "disable",
        "reenable",
        "pause",
        "resume",
        "delete",
        "move",
        "other",
        "replace",
        "close",
        "queued_none",
        "queued_chat",
        "queued_reenable",
        "queued_resume",
        "queued_close",
    ],
)
async def test_hands_result_keeps_its_source_authorization_until_send(dm, monkeypatch, change):
    svc = dm.service
    post = AsyncMock(wraps=svc.event_ledger.post)
    monkeypatch.setattr(svc.event_ledger, "post", post)
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    entered, release = asyncio.Event(), asyncio.Event()
    queued = change.startswith("queued_")
    change = change.removeprefix("queued_")
    obj, method = (svc.world_state, "publish_event") if queued else (svc.ai, "generate")
    original = getattr(obj, method)

    async def delayed(*args, **kwargs):
        if not queued or args[0] == "hands":
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(obj, method, delayed)
    async with _connected_hands(dm, token, _FakeHermesClient(), forward_events=True) as plugin:
        proxy = svc.modules.get("hands")
        session = bus._sessions["hands"]
        topic = {"topic_key": "papers"}
        target = {"origin": "owner_chat", "reply_scope": "onebot:40000"}
        if change == "close":
            task = await plugin._handle_dispatch_action(
                {
                    **target,
                    "arguments": {"goal": "调研公开论文"},
                }
            )
            task_id = task["details"]["task_id"]
        else:
            sub = await plugin._handle_subscribe_topic_action(
                {
                    **target,
                    "arguments": {**topic, "goal": "追踪公开论文", "run_immediately": True},
                }
            )
            assert sub["details"]["queued"]
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert not svc.sender.onebot.calls
            if queued:
                await _wait_bg(plugin)
            if change == "chat":
                target_module = svc.modules.chat_platforms["onebot"]
                await svc.life_engine.set_module_enabled(target_module, False)
                await svc.life_engine.set_module_enabled(target_module, True)
            elif change in {"disable", "reenable"}:
                await svc.life_engine.set_module_enabled(proxy, False)
                await _wait_until(lambda: not plugin.client.module_enabled)
                if change == "reenable":
                    await svc.life_engine.set_module_enabled(proxy, True)
                    await _wait_until(lambda: plugin.client.module_enabled)
            elif change in {"pause", "resume"}:
                for enabled in [False, True] if change == "resume" else [False]:
                    args = {**topic, "enabled": enabled}
                    # A core-initiated RPC waits for the event queue to drain.
                    # Change plugin state directly while this event is queued.
                    result = (
                        await plugin._rpc_topics_toggle(args)
                        if queued
                        else await proxy.call_custom_rpc("hands.topics.toggle", args)
                    )
                    assert result["ok"]
            elif change == "delete":
                assert (await proxy.call_custom_rpc("hands.topics.delete", topic))["ok"]
            elif change in {"move", "other", "replace"}:
                result = await proxy.call_custom_rpc(
                    "hands.topics.upsert",
                    {
                        "topic_key": "other" if change == "other" else "papers",
                        "goal": "关注天气预报" if change == "replace" else "关注公开论文",
                        "reply_scope": "onebot:40000" if change == "replace" else "owner:20000",
                    },
                )
                assert result["ok"]
            elif change == "close":
                args = {"task_id": task_id}
                result = (
                    await plugin._rpc_tasks_close(args)
                    if queued
                    else await proxy.call_custom_rpc("hands.tasks.close", args)
                )
                assert result["status"] == "done"
        finally:
            release.set()
        await _wait_bg(plugin)
        await _wait_until(lambda: session.domain_completed_seq == session.domain_enqueued_seq)
        await _wait_until(lambda: not svc.background_tasks)
        assert len(svc.sender.onebot.calls) == int(change in {"none", "other"})
        if queued:
            posts = [c for c in post.await_args_list if c.args[:1] == ("hands",)]
            assert len(posts) == int(change == "none")


async def test_disabled_hands_cannot_launch_even_forced_admin_runs(dm):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    async with _connected_hands(dm, token, hermes) as plugin:
        proxy = svc.modules.get("hands")
        await svc.life_engine.set_module_enabled(proxy, False)
        await _wait_until(lambda: not plugin._module_enabled)
        assert not proxy.enabled and not plugin.client.module_enabled
        topic = {"topic_key": "research"}
        result = await proxy.call_custom_rpc(
            "hands.topics.upsert",
            {
                **topic,
                "goal": "关注公开论文",
                "run_immediately": True,
                "reply_scope": "owner:20000",
            },
        )
        assert result["ok"] and not result["queued"] and result["reason"] == "plugin_disabled"
        run = await proxy.call_custom_rpc("hands.topics.run_now", {**topic, "force": True})
        assert not run["queued"] and run["reason"] == "plugin_disabled"
        reason = await plugin._handle_dispatch_action({"arguments": {"goal": "研究进展"}})
        assert reason["reason"] == "plugin_disabled"
        sub = plugin.radar.topics["research"]
        dm.time[0] = sub.next_run_at + 1
        assert await plugin._tick_radar() is None
        assert not hermes.created and not sub.last_notified_at and not plugin.store.run_seq
        await svc.life_engine.set_module_enabled(proxy, True)
        await _wait_until(lambda: plugin._module_enabled)
        assert await plugin._tick_radar() == "research"
        await _wait_bg(plugin)
        assert len(hermes.chats) == 1
        plugin.client.emit_world_event.assert_awaited_once()


@pytest.mark.parametrize("radar", [False, True])
@pytest.mark.parametrize("start_disabled", [False, True])
async def test_disable_and_reenable_during_connect_only_blocks_the_old_request(
    dm, radar, start_disabled
):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    if start_disabled:
        async with dm.store.transaction():
            await dm.store.db.execute("INSERT OR REPLACE INTO module_switches VALUES ('hands',0)")
    hermes = _FakeHermesClient()
    checking, healthy = asyncio.Event(), asyncio.Event()
    locking, release = asyncio.Event(), asyncio.Event()
    lock_model = hermes.lock_model

    async def health_check():
        checking.set()
        await healthy.wait()
        return True

    async def delayed(*args, **kwargs):
        locking.set()
        await release.wait()
        return await lock_model(*args, **kwargs)

    hermes.health_check = health_check
    hermes.lock_model = delayed
    async with _connected_hands(dm, token, hermes) as plugin:
        await asyncio.wait_for(checking.wait(), timeout=2)
        proxy = svc.modules.get("hands")
        if start_disabled:
            assert not proxy.enabled and not plugin.client.module_enabled
            await svc.life_engine.set_module_enabled(proxy, True)
            await _wait_until(lambda: plugin.client.module_enabled)
        topic = {"topic_key": "science"}
        if radar:
            await proxy.call_custom_rpc("hands.topics.upsert", {**topic, "goal": "关注公开论文"})

        async def start():
            if radar:
                result = await proxy.call_custom_rpc(
                    "hands.topics.run_now", {**topic, "force": False}
                )
                assert result["queued"]
            else:
                result = await plugin._handle_dispatch_action({"arguments": {"goal": "研究进展"}})
                assert result["reason"] == "dispatched"
            await asyncio.wait_for(locking.wait(), timeout=2)

        await start()
        await svc.life_engine.set_module_enabled(proxy, False)
        await _wait_until(lambda: not plugin.client.module_enabled)
        await svc.life_engine.set_module_enabled(proxy, True)
        await _wait_until(lambda: plugin.client.module_enabled)
        # Both notifications are still behind on_connect. The reader already
        # saw the disable, so this turn must not reach chat or claim a cooldown.
        assert plugin._disable_seq == int(start_disabled)
        release.set()
        await _wait_bg(plugin)
        assert not hermes.chats and not plugin.store.recent_completed
        plugin.client.emit_world_event.assert_not_awaited()

        locking.clear()
        release.clear()
        await start()
        healthy.set()
        await _wait_until(
            lambda: plugin._disable_seq == 1 + int(start_disabled) and plugin._module_enabled
        )
        release.set()
        await _wait_bg(plugin)
        assert len(hermes.chats) == len(plugin.store.recent_completed) == 1
        plugin.client.emit_world_event.assert_awaited_once()


@pytest.mark.parametrize("entry", ["dispatch", "manual", "admin", "scheduled"])
async def test_requests_cannot_cross_a_disable_during_state_restore(entry):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    topic = {"topic_key": "science"}
    sub = plugin.radar.upsert(**topic, goal="关注公开论文", reply_scope="owner:20000")
    kv[STATE_RADAR_KV_KEY] = plugin.radar.export_dict()
    now = sub.next_run_at + 1

    async def read(key):
        if key == STATE_KV_KEY:
            await plugin._on_switch(False)
            await plugin._on_switch(True)
        return kv.get(key)

    plugin.client.state_get.side_effect = read
    if entry == "scheduled":
        assert await plugin._tick_radar(now=now) is None
    elif entry == "dispatch":
        result = await plugin._handle_dispatch_action({"arguments": {"goal": "旧请求"}})
        assert result["reason"] == "plugin_disabled"
    elif entry == "manual":
        result = await plugin._handle_run_topic_action(
            {"origin": "owner_chat", "reply_scope": "owner:20000", "arguments": topic}
        )
        assert result["reason"] == "plugin_disabled"
    else:
        result = await plugin._rpc_topics_run_now({**topic, "force": True})
        assert not result["queued"] and result["reason"] == "plugin_disabled"
    assert not plugin._bg_tasks and not plugin.store.run_seq and not hermes.created
    # A fresh tick still sees the due subscription. The rejected request has
    # neither advanced the schedule nor consumed the global stagger interval.
    assert await plugin._tick_radar(now=now) == "science"
    await _wait_bg(plugin)
    assert len(hermes.chats) == len(events) == 1


@pytest.mark.parametrize("origin", ["admin", "owner_chat", "planner"])
@pytest.mark.parametrize("initially_disabled", [True, False])
async def test_enable_during_topic_save_preserves_config_without_starting_a_run(
    origin, initially_disabled
):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    if initially_disabled:
        await plugin._on_switch(False)

    async def save(key, value):
        kv[key] = value
        if not initially_disabled:
            await plugin._on_switch(False)
        await plugin._on_switch(True)

    plugin.client.state_set.side_effect = save
    args = {"topic_key": "science", "goal": "关注公开论文", "run_immediately": True}
    if origin == "admin":
        result = await plugin._rpc_topics_upsert(args)
        assert result["ok"] and not result["queued"] and result["reason"] == "plugin_disabled"
    else:
        request = {"origin": origin, "arguments": args}
        if origin == "owner_chat":
            request["reply_scope"] = "owner:20000"
        result = await plugin._handle_subscribe_topic_action(request)
        assert result["reason"] == "subscribed" and not result["details"]["queued"]
    (saved,) = kv[STATE_RADAR_KV_KEY]["topics"]
    assert saved["goal"] == args["goal"] and saved["enabled"] and saved["last_status"] == "never"
    assert not plugin.store.run_seq and not plugin._bg_tasks and not hermes.created and not events


@pytest.mark.parametrize("failed", [True, False])
@pytest.mark.parametrize("origin", ["owner_chat", "planner", "offline_planner"])
async def test_reenabled_hands_keeps_sent_task_history_without_returning_old_results(
    origin, failed
):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    chat = hermes.chat

    async def delayed(*args, **kwargs):
        response = await chat(*args, **kwargs)
        await plugin._on_switch(False)
        await plugin._on_switch(True)
        if origin == "offline_planner":
            plugin.client._connected = False
        if failed:
            raise HermesClientError("hermes_busy", "busy")
        return response

    hermes.chat = delayed
    request = {"origin": "planner", "arguments": {"goal": "已发送的请求"}}
    if origin == "owner_chat":
        request.update(origin=origin, reply_scope="owner:20000")
    result = await plugin._handle_dispatch_action(request)
    await _wait_bg(plugin)
    assert len(hermes.chats) == 1 and not plugin._planner_results
    plugin.client._connected = True
    plugin.client.welcome_payload = {"enabled": True}
    await plugin._ensure_state_loaded()
    assert not events and kv[STATE_KV_KEY] == plugin.store.export_dict()
    task = plugin.store.active_tasks[result["details"]["task_id"]]
    assert task.status == ("failed" if failed else "idle")
    (completed,) = plugin.store.recent_completed
    assert completed.task_id == task.task_id and completed.ok is not failed


async def test_switches_queued_behind_connect_preserve_only_new_planner_memos():
    plugin, hermes, _, events = _make_plugin_with_fakes()
    chat = hermes.chat

    async def disconnect(*args, **kwargs):
        plugin.client._connected = False
        return await chat(*args, **kwargs)

    async def queue_memo():
        result = await plugin._handle_dispatch_action(
            {"origin": "planner", "arguments": {"goal": "调研最新进展"}}
        )
        await _wait_bg(plugin)
        assert len(plugin._planner_results) == 1
        return result["details"]["task_id"]

    async def reconnect():
        plugin.client._connected = True
        plugin.client.welcome_payload = {"enabled": True}
        await plugin._ensure_state_loaded()
        assert not plugin._planner_results

    hermes.chat = disconnect
    await queue_memo()
    notifications = asyncio.Queue()
    for enabled in (False, True):
        await plugin.client._dispatch_session_frame(
            plugin.client._ws, {"type": "module.switch", "enabled": enabled}, notifications
        )
    await reconnect()
    assert not events

    new_id = await queue_memo()
    while not notifications.empty():
        kind, enabled = notifications.get_nowait()
        assert kind == "switch"
        await plugin._on_switch(enabled)
    await reconnect()
    assert [event["payload"]["task_id"] for event in events] == [new_id]


@pytest.mark.parametrize("case", ["updated", "no_update", "failed", "saving", "paused", "setup"])
async def test_reenable_settles_only_sent_radar_turns_without_marking_them_notified(case):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    now = 1_750_000_000.0
    plugin._clock = lambda: now
    topic = {"topic_key": "science"}
    await plugin._handle_subscribe_topic_action(
        {"origin": "planner", "arguments": {**topic, "goal": "关注公开论文"}}
    )
    sub = plugin.radar.topics["science"]
    plugin.radar.record_success(
        "science", updated=True, summary="已收到的简报", content_hash="previous", now=now
    )
    notified_at = sub.last_notified_at
    await plugin._persist_radar_state()
    now = sub.next_run_at + 1
    chat = hermes.chat

    async def cycle():
        await plugin._on_switch(False)
        await plugin._on_switch(True)

    async def fail_setup(*args, **kwargs):
        await cycle()
        raise HermesClientError("hermes_busy", "busy")

    async def save(key, value):
        kv[key] = value
        if key == STATE_RADAR_KV_KEY and not plugin._disable_seq:
            await cycle()

    async def delayed(sid, *args, **kwargs):
        await chat(sid, *args, **kwargs)
        if case == "paused":
            await plugin._rpc_topics_toggle({**topic, "enabled": False})
        if case != "saving":
            await cycle()
        if case == "failed":
            raise HermesClientError("hermes_busy", "busy")
        return HermesChatResult(sid, "[NO_UPDATE]" if case == "no_update" else "论文有新进展")

    if case == "setup":
        hermes.lock_model = fail_setup
    if case == "saving":
        plugin.client.state_set.side_effect = save
    hermes.chat = delayed
    assert await plugin._tick_radar() == "science"
    await _wait_bg(plugin)
    assert not events and not plugin._planner_results
    assert kv[STATE_RADAR_KV_KEY] == plugin.radar.export_dict()
    if case in {"paused", "setup"}:
        current = plugin.radar.topics["science"]
        assert current.enabled == (case == "setup")
        assert current.run_count == 1 and current.next_run_at < now
        assert not plugin.store.recent_completed
        return

    assert sub.run_count == 2 and sub.last_run_at == now
    assert sub.last_status == ("updated" if case == "saving" else case)
    assert sub.last_notified_at == notified_at and sub.last_content_hash == "previous"
    if case != "no_update":
        (completed,) = plugin.store.recent_completed
        assert completed.ok == (case != "failed")
    now += 30
    assert await plugin._tick_radar() is None and len(hermes.chats) == 1

    # The first report after re-enabling is still due at the next regular
    # interval, even if identical to the one suppressed during the switch.
    hermes.chat = AsyncMock(side_effect=lambda sid, *a, **kw: HermesChatResult(sid, "论文有新进展"))
    for attempt in range(2):
        now = sub.next_run_at + 1
        assert await plugin._tick_radar() == "science"
        await _wait_bg(plugin)
        assert len(events) == 1 and events[0]["event_type"] == "hands_topic_updated"
        prompt = hermes.chat.await_args.args[1]
        recheck = attempt == 0 and case in {"updated", "saving"}
        assert ("上轮更新未通知" in prompt) == recheck
        if recheck:
            assert "[上轮简报]" not in prompt
    assert sub.last_status == "no_update"


@pytest.mark.parametrize(
    ("scope", "interruption"),
    [
        ("owner:20000", "reconnected"),
        ("onebot:40000", "offline"),
        ("owner:20000", "saving"),
        ("owner:20000", "pause_while_saving"),
        ("owner:20000", "edit_while_saving"),
        ("onebot:40000", "uncertain_send"),
    ],
)
async def test_directed_radar_only_dedupes_attempted_notifications(scope, interruption):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    now = 1_750_000_000.0
    plugin._clock = lambda: now
    topic = "science"
    await plugin._handle_subscribe_topic_action(
        {
            "origin": "owner_chat",
            "reply_scope": scope,
            "arguments": {"topic_key": topic, "goal": "核实论文发布进展"},
        }
    )
    sub = plugin.radar.topics[topic]
    plugin.radar.record_success(
        topic, updated=True, summary="已通知的旧简报", content_hash="previous", now=now
    )
    notified_at = sub.last_notified_at
    await plugin._persist_radar_state()
    report = "新论文已发布"

    async def chat(sid, *args, **kwargs):
        if interruption == "offline":
            plugin.client._connected = False
        if interruption == "reconnected":
            plugin.client.welcome_payload = {"enabled": True}
            await plugin._ensure_state_loaded()
        return HermesChatResult(sid, report)

    saved_edits = []

    async def save(key, value):
        kv[key] = value
        if key != STATE_RADAR_KV_KEY or saved_edits:
            return
        if interruption == "saving":
            plugin.client.welcome_payload = {"enabled": True}
        if interruption in {"pause_while_saving", "edit_while_saving"}:
            if interruption == "pause_while_saving":
                change = plugin._rpc_topics_toggle({"topic_key": topic, "enabled": False})
            else:
                change = plugin._handle_subscribe_topic_action(
                    {
                        "origin": "owner_chat",
                        "reply_scope": scope,
                        "arguments": {"topic_key": topic, "goal": "核实论文发布进展"},
                    }
                )
            saved_edits.append(asyncio.create_task(change))
            await _wait_until(lambda: plugin.radar.topics[topic] is not sub)

    uncertain = interruption == "uncertain_send"
    if uncertain:
        plugin.client.emit_world_event.side_effect = PluginRpcError("plugin_disconnected")
    hermes.chat = chat
    plugin.client.state_set.side_effect = save
    now = sub.next_run_at + 1
    assert await plugin._tick_radar() == topic
    await _wait_bg(plugin)
    if saved_edits:
        await asyncio.gather(*saved_edits)
        if interruption == "pause_while_saving":
            await plugin._rpc_topics_toggle({"topic_key": topic, "enabled": True})
        sub = plugin.radar.topics[topic]
    plugin.client._connected = True
    plugin.client.welcome_payload = {"enabled": True}
    plugin.client.state_set.side_effect = lambda key, value: kv.__setitem__(key, value)
    await plugin._ensure_state_loaded()
    assert not events and not plugin._planner_results
    assert plugin.client.emit_world_event.await_count == int(uncertain)
    assert sub.last_run_at == now and sub.next_run_at > now and sub.run_count == 2
    assert sub.last_summary == report and plugin.store.recent_completed[0].ok
    assert sub.last_notified_at == (now if uncertain else notified_at)
    if uncertain:
        assert sub.last_content_hash and sub.last_content_hash != "previous"
    else:
        assert sub.last_content_hash == "previous"
    assert kv[STATE_RADAR_KV_KEY] == plugin.radar.export_dict()

    # A cold plugin should only report a fresh finding on its regular schedule.
    restored, fresh_hermes, saved, delivered = _make_plugin_with_fakes()
    saved.update(kv)
    restored._clock = lambda: now
    fresh_hermes.chat = AsyncMock(side_effect=lambda sid, *a, **kw: HermesChatResult(sid, report))
    assert await restored._tick_radar() is None
    assert not delivered and not fresh_hermes.chat.called
    for attempt in range(2):
        now = restored.radar.topics[topic].next_run_at + 1
        assert await restored._tick_radar() == topic
        await _wait_bg(restored)
        prompt = fresh_hermes.chat.await_args.args[1]
        if not uncertain and attempt == 0:
            assert "上轮更新未通知" in prompt and "重新核实" in prompt
            assert report not in prompt and "[上轮简报]" not in prompt
        else:
            assert "[上轮简报]" in prompt and "上轮更新未通知" not in prompt
        assert len(delivered) == int(not uncertain)
    if delivered:
        assert delivered[0]["payload"]["reply_scope"] == scope
        assert delivered[0]["payload"]["scheduled"] is True


@pytest.mark.parametrize("radar", [False, True])
async def test_switch_while_reporting_activity_prevents_hermes_launch(radar):
    plugin, hermes, _, events = _make_plugin_with_fakes()

    async def switch(*args, **kwargs):
        plugin.client.module_enabled = False

    plugin.client.report_activity.side_effect = switch
    args = {"goal": "关注公开论文"}
    if radar:
        await plugin._rpc_topics_upsert({**args, "topic_key": "research", "run_immediately": True})
    else:
        await plugin._handle_dispatch_action({"arguments": args})
    await _wait_bg(plugin)
    assert not events and not hermes.created and not plugin.store.active_tasks
    assert not plugin._running_topics and not plugin._pending_dispatches
    if radar:
        assert plugin.radar.topics["research"].last_status == "never"


@pytest.mark.parametrize("radar", [False, True])
async def test_hands_switch_during_model_lock_prevents_first_chat(dm, radar):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    locking, release = asyncio.Event(), asyncio.Event()
    lock_model = hermes.lock_model

    async def delayed(*args, **kwargs):
        locking.set()
        await release.wait()
        return await lock_model(*args, **kwargs)

    hermes.lock_model = delayed
    async with _connected_hands(dm, token, hermes) as plugin:
        proxy = svc.modules.get("hands")
        if radar:
            result = await proxy.call_custom_rpc(
                "hands.topics.upsert",
                {"topic_key": "science", "goal": "关注公开论文", "run_immediately": True},
            )
            assert result["queued"]
        else:
            result = await plugin._handle_dispatch_action({"arguments": {"goal": "关注公开论文"}})
            assert result["reason"] == "dispatched"
        await asyncio.wait_for(locking.wait(), timeout=2)
        await svc.life_engine.set_module_enabled(proxy, False)
        await _wait_until(lambda: not plugin._module_enabled)
        assert not proxy.enabled and not plugin.client.module_enabled
        release.set()
        await _wait_bg(plugin)
        assert not hermes.chats and hermes.archived == ["hs_1"]
        assert not plugin._running_topics and not plugin._bg_tasks
        assert not plugin.store.active_tasks and not plugin.store.recent_completed
        plugin.client.emit_world_event.assert_not_awaited()
        if radar:
            assert plugin.radar.topics["science"].last_status == "never"
        else:
            assert not (await plugin.client.state_get(STATE_KV_KEY))["active_tasks"]


@pytest.mark.parametrize(
    "mode", ["task", "fork", "resume", "handoff", "rebuild", "oneshot", "topic"]
)
async def test_reenable_during_session_setup_does_not_revive_unsent_turn(mode):
    plugin, hermes, kv, events = _make_plugin_with_fakes(max_turns_per_session=2)
    result = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = result["details"]["task_id"]
    rec = plugin.store.active_tasks[tid]
    sid = rec.hermes_session_id
    args = {"goal": "本轮未发送的任务"}
    if mode == "fork":
        args["fork_from_task_id"] = tid
    elif mode in {"resume", "handoff", "rebuild"}:
        args["resume_task_id"] = tid
        if mode == "resume":
            args["model_tier"] = "deep"
        elif mode == "handoff":
            rec.turns = plugin.store.max_turns_per_session
        else:
            hermes.fail_once_404_for.add(sid)
    else:
        args["mode"] = mode
        if mode == "topic":
            args["topic_key"] = "science"
    before = plugin.store.export_dict()
    lock_model = hermes.lock_model

    async def cycle_switch(*a, **kw):
        await plugin._on_switch(False)
        await plugin._on_switch(True)
        return await lock_model(*a, **kw)

    hermes.lock_model = cycle_switch
    assert (await plugin._handle_dispatch_action({"arguments": args}))["status"] == "done"
    await _wait_bg(plugin)
    assert not plugin._bg_tasks and not plugin._pending_dispatches
    assert plugin.store.active_tasks[tid] is rec
    assert kv[STATE_KV_KEY] == plugin.store.export_dict() == {**before, "run_seq": 2}
    assert len(events) == 1 and len(hermes.chats) == (2 if mode == "handoff" else 1)
    assert all(args["goal"] not in message for _, message, _ in hermes.chats)
    assert sid not in hermes.archived
    if mode == "oneshot":
        assert hermes.deleted == ["hs_2"]
    elif mode != "resume":
        assert hermes.archived == ["hs_fork_2" if mode == "fork" else "hs_2"]

    hermes.lock_model = lock_model
    assert (await plugin._handle_dispatch_action({"arguments": args}))["status"] == "done"
    await _wait_bg(plugin)
    assert len(events) == 2 and args["goal"] in hermes.chats[-1][1]


async def test_disconnect_during_close_cannot_restore_an_already_removed_task():
    plugin, hermes, kv, _ = _make_plugin_with_fakes()
    initial = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = initial["details"]["task_id"]
    archiving = asyncio.Event()

    async def archive(_sid):
        archiving.set()
        await asyncio.Event().wait()

    hermes.archive_session = archive
    close = asyncio.create_task(plugin._rpc_tasks_close({"task_id": tid}))
    await asyncio.wait_for(archiving.wait(), timeout=2)
    plugin.client._connected = False
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close
    plugin.client._connected = True
    plugin.client.welcome_payload = {"enabled": True}
    await plugin._ensure_state_loaded()
    assert not plugin.store.active_tasks and not kv[STATE_KV_KEY]["active_tasks"]
    restored, _, saved, _ = _make_plugin_with_fakes()
    saved.update(kv)
    await restored._ensure_state_loaded()
    assert not restored.store.active_tasks


@pytest.mark.parametrize(
    ("ref", "reason"),
    [("resume_task_id", "task_not_found"), ("fork_from_task_id", "fork_source_not_found")],
)
async def test_expired_reference_still_completes_cleanup(ref, reason, monkeypatch):
    plugin, hermes, kv, _ = _make_plugin_with_fakes()
    now = 1750000000.0
    plugin._clock = lambda: now
    cleaned = []
    monkeypatch.setattr(plugin.exchange, "cleanup_task_inbox", cleaned.append)
    initial = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = initial["details"]["task_id"]
    sid = plugin.store.active_tasks[tid].hermes_session_id
    now += plugin.store.task_ttl_seconds + 1
    result = await plugin._handle_dispatch_action({"arguments": {"goal": "延续查询", ref: tid}})
    assert result["status"] == "gated_skip" and result["reason"] == reason
    assert not plugin.store.active_tasks and not kv[STATE_KV_KEY]["active_tasks"]
    assert cleaned == [tid] and hermes.archived == [sid]
    assert tid not in plugin._task_locks and not plugin._bg_tasks


@pytest.mark.parametrize("operation", ["create_session", "lock_model", "chat"])
async def test_fork_waits_for_a_source_session_instead_of_starting_empty(operation):
    plugin, hermes, _, _ = _make_plugin_with_fakes()
    creating, release = asyncio.Event(), asyncio.Event()
    original = getattr(hermes, operation)

    async def delayed(*args, **kwargs):
        creating.set()
        await release.wait()
        return await original(*args, **kwargs)

    setattr(hermes, operation, delayed)
    result = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    tid = result["details"]["task_id"]
    fork = {"arguments": {"goal": "分叉查询", "fork_from_task_id": tid}}
    try:
        await asyncio.wait_for(creating.wait(), timeout=2)
        blocked = await plugin._handle_dispatch_action(fork)
        assert blocked["status"] == "gated_skip" and blocked["reason"] == "fork_source_not_ready"
        assert list(plugin.store.active_tasks) == [tid]
    finally:
        release.set()
        await _wait_bg(plugin)
    assert len(hermes.created) == 1 and not hermes.forked
    assert (await plugin._handle_dispatch_action(fork))["status"] == "done"
    await _wait_bg(plugin)
    assert len(hermes.forked) == 1 and hermes.forked[0][0] == hermes.created[0]["sid"]


async def test_failed_initial_model_lock_does_not_allow_fork_from_empty_session():
    plugin, hermes, _, _ = _make_plugin_with_fakes()
    hermes.lock_model = AsyncMock(side_effect=HermesClientError("hermes_unreachable"))
    initial = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = initial["details"]["task_id"]
    assert plugin.store.active_tasks[tid].status == "failed"
    result = await plugin._handle_dispatch_action(
        {"arguments": {"goal": "分叉查询", "fork_from_task_id": tid}}
    )
    await _wait_bg(plugin)
    assert result["reason"] == "fork_source_not_ready"
    assert not hermes.forked and not hermes.chats


@pytest.mark.parametrize("fork", [False, True])
async def test_restart_during_initial_chat_preserves_session_without_replay(fork):
    plugin, hermes, kv, _ = _make_plugin_with_fakes()
    args = {"goal": "追踪项目"}
    if fork:
        parent = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
        await _wait_bg(plugin)
        args["fork_from_task_id"] = parent["details"]["task_id"]
    sent, chat = asyncio.Event(), hermes.chat

    async def delayed(*args, **kwargs):
        await chat(*args, **kwargs)
        sent.set()
        await asyncio.Event().wait()

    hermes.chat = delayed
    result = await plugin._handle_dispatch_action({"arguments": args})
    tid = result["details"]["task_id"]
    try:
        await asyncio.wait_for(sent.wait(), timeout=2)
        sid = hermes.chats[-1][0]
    finally:
        await plugin.client.stop()
        await plugin.close()
    restored, fresh_hermes, saved, _ = _make_plugin_with_fakes()
    saved.update(kv)
    await restored._ensure_state_loaded()
    rec = restored.store.active_tasks[tid]
    assert rec.hermes_session_id == sid and rec.status == "idle" and rec.turns == 0
    assert not fresh_hermes.chats and not restored._bg_tasks
    assert (await restored._rpc_tasks_close({"task_id": tid}))["details"]["session_cleaned"]
    assert fresh_hermes.archived == [sid]


@pytest.mark.parametrize("missing_at", ["lock_model", "chat"])
async def test_missing_session_rebuild_adopts_the_new_session_only_after_handoff(missing_at):
    plugin, hermes, kv, _ = _make_plugin_with_fakes()
    result = await plugin._handle_dispatch_action({"arguments": {"goal": "原有项目记录"}})
    await _wait_bg(plugin)
    tid = result["details"]["task_id"]
    old = plugin.store.active_tasks[tid]
    sid, summary = old.hermes_session_id, old.last_summary
    args = {"goal": "继续查阅", "resume_task_id": tid}
    if missing_at == "chat":
        hermes.fail_once_404_for.add(sid)
    else:
        args["model_tier"] = "deep"
    snapshot = {}

    async def fail_rebuild(candidate, **kwargs):
        if candidate == sid:
            raise HermesClientError("hermes_session_not_found")
        snapshot.update(kv[STATE_KV_KEY])
        raise HermesClientError("hermes_timeout")

    hermes.lock_model = fail_rebuild
    await plugin._handle_dispatch_action({"arguments": args})
    await _wait_bg(plugin)
    assert snapshot["active_tasks"][0]["hermes_session_id"] == sid
    assert old.hermes_session_id == sid and old.last_summary == summary
    assert old.not_submitted and old.status == "failed"
    assert hermes.archived == [hermes.created[-1]["sid"]]
    restored, fresh, saved, _ = _make_plugin_with_fakes()
    saved[STATE_KV_KEY] = snapshot
    fresh.seq = hermes.seq
    fresh.fail_once_404_for.add(sid)
    await restored._ensure_state_loaded()
    assert not fresh.chats
    await restored._handle_dispatch_action({"arguments": args})
    await _wait_bg(restored)
    (chat,) = fresh.chats
    assert summary in chat[1] and args["goal"] in chat[1]
    assert chat[0] != sid and restored.store.active_tasks[tid].hermes_session_id == chat[0]
    assert saved[STATE_KV_KEY]["active_tasks"][0]["hermes_session_id"] == chat[0]


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("cleaned", [False, True])
async def test_close_distinguishes_local_closure_from_remote_cleanup(delete, cleaned):
    plugin, hermes, kv, _ = _make_plugin_with_fakes()
    first = await plugin._handle_dispatch_action({"arguments": {"goal": "本地工单"}})
    await _wait_bg(plugin)
    tid = first["details"]["task_id"]
    sid = plugin.store.active_tasks[tid].hermes_session_id
    hermes.delete_session = AsyncMock(return_value=cleaned)
    hermes.archive_session = AsyncMock(return_value=cleaned)
    result = await plugin._rpc_tasks_close({"task_id": tid, "delete_session": delete})
    assert result["status"] == "done" and result["reason"] == "closed"
    assert result["details"]["session_cleaned"] is cleaned
    assert result["details"]["deleted"] is (cleaned and delete)
    assert ("未确认" in result["summary"]) is not cleaned
    assert tid not in plugin.store.active_tasks
    assert kv[STATE_KV_KEY] == plugin.store.export_dict()
    (hermes.delete_session if delete else hermes.archive_session).assert_awaited_once_with(sid)
    (hermes.archive_session if delete else hermes.delete_session).assert_not_awaited()


@pytest.mark.parametrize("interrupt", ["none", "close", "stop"])
async def test_handoff_records_success_before_archiving_the_previous_session(interrupt):
    plugin, hermes, kv, events = _make_plugin_with_fakes(max_turns_per_session=2)
    result = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = result["details"]["task_id"]
    rec = plugin.store.active_tasks[tid]
    rec.turns = 2
    old_sid = rec.hermes_session_id
    archiving, release = asyncio.Event(), asyncio.Event()

    async def archive(sid):
        if sid == old_sid:
            archiving.set()
            await release.wait()
        hermes.archived.append(sid)
        return True

    hermes.archive_session = archive
    await plugin._handle_dispatch_action({"arguments": {"goal": "继续", "resume_task_id": tid}})
    closing = None
    try:
        await asyncio.wait_for(archiving.wait(), timeout=2)
        assert rec.handoff_count == 1 and rec.turns == 1 and rec.status == "idle"
        assert kv[STATE_KV_KEY] == plugin.store.export_dict()
        assert len(events) == 2 and events[-1]["event_type"] == "hands_task_completed"
        if interrupt != "none":
            closing = asyncio.create_task(
                plugin._rpc_tasks_close({"task_id": tid}) if interrupt == "close" else plugin.stop()
            )
            await asyncio.sleep(0)
            assert not closing.done()
    finally:
        release.set()
        await _wait_bg(plugin)
    outcome = await closing if closing else None
    if interrupt == "close":
        assert outcome["details"]["session_cleaned"] is True
        assert hermes.archived == [old_sid, rec.hermes_session_id]
    else:
        assert hermes.archived == [old_sid]


@pytest.mark.parametrize("phase", ["lock_model", "first_chat"])
@pytest.mark.parametrize("interruption", ["error", "timeout", "close"])
async def test_handoff_interrupted_before_session_swap(phase, interruption):
    plugin, hermes, kv, events = _make_plugin_with_fakes(max_turns_per_session=2)
    initial = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = initial["details"]["task_id"]
    follow_up = {"arguments": {"goal": "跟进工单", "resume_task_id": tid}}
    await plugin._handle_dispatch_action(follow_up)
    await _wait_bg(plugin)
    rec = plugin.store.active_tasks[tid]
    original, summary = rec.hermes_session_id, rec.last_summary
    assert rec.turns == 2
    lock_model, chat, locking = hermes.lock_model, hermes.chat, asyncio.Event()
    code = "hermes_session_conflict" if phase == "first_chat" else "hermes_unreachable"

    async def interrupted(*args, **kwargs):
        if phase == "first_chat" and args[0] == original:
            return await chat(*args, **kwargs)
        locking.set()
        if interruption == "error":
            raise HermesClientError(code)
        await asyncio.Event().wait()

    if phase == "first_chat":
        hermes.chat = interrupted
    else:
        hermes.lock_model = interrupted
    if interruption == "timeout":
        plugin._task_timeout = 0.05
    await plugin._handle_dispatch_action(follow_up)
    await asyncio.wait_for(locking.wait(), timeout=2)
    candidate = hermes.created[-1]["sid"]
    assert candidate != original
    if interruption == "close":
        # Close owns the live session. The interrupted handoff owns only its candidate.
        await plugin._close_task_impl(tid)
        assert not kv[STATE_KV_KEY]["active_tasks"] and len(events) == 2
        assert sorted(hermes.archived) == sorted([original, candidate])
        return

    await _wait_bg(plugin)
    assert hermes.archived == [candidate] and not hermes.deleted
    assert rec.status == "failed" and rec.hermes_session_id == original
    assert rec.last_summary == summary and rec.turns == 2 and rec.handoff_count == 0
    assert kv[STATE_KV_KEY]["active_tasks"] == [rec.to_dict()]
    assert rec.last_error == ("hermes_timeout" if interruption == "timeout" else code)
    assert rec.not_submitted == (phase == "lock_model")
    assert events[-1]["payload"].get("result_unconfirmed", False) == (
        phase == "first_chat" and interruption == "timeout"
    )

    # A retry must extract history from the original session and keep the replacement live.
    hermes.lock_model = lock_model
    hermes.chat = chat
    plugin._task_timeout = 15
    await plugin._handle_dispatch_action(follow_up)
    await _wait_bg(plugin)
    replacement = hermes.created[-1]["sid"]
    assert [sid for sid, *_ in hermes.chats[-2:]] == [original, replacement]
    assert rec.status == "idle" and rec.hermes_session_id == replacement
    assert not rec.not_submitted and not rec.last_error
    assert rec.turns == 1 and rec.handoff_count == 1
    assert hermes.archived == [candidate, original] and not hermes.deleted


@pytest.mark.parametrize("mode", ["oneshot", "topic"])
@pytest.mark.parametrize("interruption", ["timeout", "stop"])
async def test_temporary_session_cleanup_on_cancellation(mode, interruption):
    plugin, hermes, _, events = _make_plugin_with_fakes()
    locking = asyncio.Event()

    async def blocked(*args, **kwargs):
        locking.set()
        await asyncio.Event().wait()

    hermes.lock_model = blocked
    if interruption == "timeout":
        plugin._task_timeout = 0.05
    args = {"mode": mode, "goal": "关注公开论文"}
    if mode == "topic":
        args["topic_key"] = "science"
    await plugin._handle_dispatch_action({"arguments": args})
    await asyncio.wait_for(locking.wait(), timeout=2)
    if interruption == "stop":
        await plugin.stop()
        assert not events
    else:
        await _wait_bg(plugin)
        assert events[-1]["payload"]["error"] == "hermes_timeout"
        assert events[-1]["payload"]["not_submitted"] is True
        assert "未提交执行" in events[-1]["summary"]
    assert not hermes.chats and not plugin._bg_tasks
    assert hermes.deleted == (["hs_1"] if mode == "oneshot" else [])
    assert hermes.archived == (["hs_1"] if mode == "topic" else [])


@pytest.mark.parametrize("handoff", [False, True])
async def test_switch_during_chat_allows_sent_turn_but_not_a_followup(handoff):
    plugin, hermes, kv, events = _make_plugin_with_fakes(max_turns_per_session=2)
    initial = await plugin._handle_dispatch_action({"arguments": {"goal": "原工单"}})
    await _wait_bg(plugin)
    tid = initial["details"]["task_id"]
    rec = plugin.store.active_tasks[tid]
    if handoff:
        rec.turns = plugin.store.max_turns_per_session
    before = plugin.store.export_dict()
    sent, release = asyncio.Event(), asyncio.Event()
    chat = hermes.chat

    async def delayed(*a, **kw):
        response = await chat(*a, **kw)
        sent.set()
        await release.wait()
        return response

    hermes.chat = delayed
    await plugin._handle_dispatch_action({"arguments": {"goal": "跟进", "resume_task_id": tid}})
    await asyncio.wait_for(sent.wait(), timeout=2)
    await plugin._on_switch(False)
    release.set()
    await _wait_bg(plugin)
    assert not plugin._bg_tasks and not hermes.archived
    assert len(hermes.created) == len(events) == 1 and len(hermes.chats) == 2
    assert kv[STATE_KV_KEY] == plugin.store.export_dict()
    if handoff:
        assert kv[STATE_KV_KEY] == {**before, "run_seq": 2}
    else:
        assert rec.status == "idle" and rec.turns == 2
        assert len(plugin.store.recent_completed) == 2


async def test_radar_replaced_during_session_setup_does_not_send_previous_goal():
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    lock_model = hermes.lock_model

    async def replace_topic(*a, **kw):
        await plugin._rpc_topics_upsert({"topic_key": "science", "goal": "改为关注公开政策"})
        return await lock_model(*a, **kw)

    hermes.lock_model = replace_topic
    await plugin._rpc_topics_upsert(
        {"topic_key": "science", "goal": "关注公开论文", "run_immediately": True}
    )
    await _wait_bg(plugin)
    assert not hermes.chats and not events and hermes.archived == ["hs_1"]
    assert not plugin._running_topics and not plugin._bg_tasks
    assert not plugin.store.recent_completed
    (topic,) = kv[STATE_RADAR_KV_KEY]["topics"]
    assert topic["goal"] == "改为关注公开政策" and topic["last_status"] == "never"


@pytest.mark.parametrize(
    "scope,error,setup",
    [
        ("owner:20000", "hermes_busy", False),
        ("onebot:40000", "hermes_busy", False),
        ("owner:20000", "hermes_timeout", False),
        ("onebot:40000", "hermes_unreachable", False),
        ("onebot:40000", "hermes_unreachable", True),
    ],
)
@pytest.mark.parametrize("radar", [True, False])
async def test_failure_reply_reports_actual_outcome_in_chat_generation(
    dm, scope, radar, error, setup, monkeypatch
):
    svc = dm.service
    post = AsyncMock(wraps=svc.event_ledger.post)
    monkeypatch.setattr(svc.event_ledger, "post", post)
    consume = AsyncMock(wraps=svc.event_ledger.consume)
    monkeypatch.setattr(svc.event_ledger, "consume", consume)
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    request = {"origin": "owner_chat", "reply_scope": scope}
    async with _connected_hands(dm, token, hermes, forward_events=True) as plugin:
        if setup:
            hermes.create_session = AsyncMock(side_effect=HermesClientError(error))
            hermes.chat = AsyncMock(wraps=hermes.chat)
        if radar:
            await plugin._handle_subscribe_topic_action(
                {**request, "arguments": {"topic_key": "research", "goal": "关注公开论文"}}
            )
            sub = plugin.radar.topics["research"]
            for _ in range(5):
                dm.time[0] = sub.next_run_at + 1
                if not setup:
                    hermes.next_error = HermesClientError(error, "simulated")
                assert await plugin._tick_radar() == "research"
                await _wait_bg(plugin)
            assert not sub.enabled
        else:
            if not setup:
                hermes.next_error = HermesClientError(error, "simulated")
            await plugin._handle_dispatch_action({**request, "arguments": {"goal": "研究进展"}})
            await _wait_bg(plugin)
        await _wait_until(lambda: bool(svc.sender.onebot.calls) and not svc.background_tasks)
        (prompt,) = [item[1] for item in svc.ai.calls if item[0] == "generate"]
        trigger = prompt["current_message"]
        jit = prompt["jit_proactive_intent"]
        note = jit["intent_note"]["note"]
        assert "已经完成" not in trigger and error in jit["module_material"]
        if setup:
            hermes.chat.assert_not_awaited()
            for instruction in (trigger, note):
                assert "未提交执行" in instruction and "核对" not in instruction
            latest = (await plugin._rpc_tasks_list({}))["recent_completed"][0]
            assert latest["not_submitted"] and not latest.get("result_unconfirmed")
        elif error == "hermes_busy":
            assert "执行失败" in trigger
        else:
            for instruction in (trigger, note):
                assert "结果未确认" in instruction and "核对" in instruction
                assert "执行失败" not in instruction and "重试" not in instruction
        if radar:
            assert "自动暂停" in trigger and "恢复订阅" in trigger
            assert (
                "连续失败 5 次" if setup or error == "hermes_busy" else "连续 5 次未取得结果"
            ) in note
            assert '"auto_paused":true' in jit["module_material"]
            assert '"consecutive_failures":5' in jit["module_material"]
        else:
            assert "自动暂停" not in trigger
            assert ("重试" in trigger) == (setup or error == "hermes_busy")
        row = await dm.store.one(
            "SELECT status,consumed_by FROM event_ledger WHERE source_module='hands'"
        )
        if scope.startswith("owner:"):
            assert row is None
            consume.assert_not_awaited()
        else:
            assert tuple(row) == ("consumed", "hands")
            consume.assert_awaited_once()
            posted = next(call for call in post.await_args_list if call.args[:1] == ("hands",))
            unconfirmed = not setup and error != "hermes_busy"
            assert ("结果未确认" in posted.args[2]) == unconfirmed
            assert ("失败" in posted.args[2]) != unconfirmed
            assert posted.kwargs["payload"].get("not_submitted", False) is setup
            assert posted.kwargs["payload"].get("result_unconfirmed", False) is unconfirmed


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("change", ["unchanged", "paused", "resumed"])
async def test_paused_manual_planner_run_reconnect_checks_subscription_identity(change, failed):
    plugin, hermes, _, events = _make_plugin_with_fakes()
    topic = {"topic_key": "research"}
    request = {"origin": "planner", "arguments": topic}
    await plugin._handle_subscribe_topic_action(
        {**request, "arguments": {**topic, "goal": "关注公开论文"}}
    )
    await plugin._handle_unsubscribe_topic_action(
        {**request, "arguments": {**topic, "action": "pause"}}
    )
    chat = hermes.chat

    async def disconnect(*args, **kwargs):
        plugin.client._connected = False
        if failed:
            raise HermesClientError("hermes_busy", "busy")
        return await chat(*args, **kwargs)

    hermes.chat = disconnect
    assert (await plugin._handle_run_topic_action(request))["reason"] == "queued"
    await _wait_bg(plugin)
    assert len(plugin._planner_results) == 1 and not events
    assert not plugin.radar.topics["research"].enabled
    if change != "unchanged":
        plugin.radar.toggle("research", enabled=change == "resumed")
    plugin.client._connected = True
    for _ in range(2):
        plugin.client.welcome_payload = {"enabled": True}
        await plugin._ensure_state_loaded()
    assert not plugin._planner_results
    if change == "unchanged":
        (event,) = events
        assert event["event_type"] == ("hands_task_failed" if failed else "hands_topic_updated")
        assert event["payload"]["planner_owned"] and event["payload"]["scheduled"] is False
        assert "report_text" not in event and not plugin.radar.topics["research"].enabled
    else:
        assert not events


@pytest.mark.parametrize("change", ["unchanged", "paused", "resumed", "replaced", "deleted"])
async def test_hands_reconnect_only_reports_originating_radar_auto_pause(change):
    plugin, hermes, _, events = _make_plugin_with_fakes()
    now = 1_750_000_000.0
    plugin._clock = lambda: now
    await plugin._handle_subscribe_topic_action(
        {"origin": "planner", "arguments": {"topic_key": "research", "goal": "关注公开论文"}}
    )
    sub = plugin.radar.topics["research"]

    async def fail(*args, **kwargs):
        if sub.consecutive_failures == 4:
            plugin.client._connected = False
        raise HermesClientError("hermes_busy", "busy")

    hermes.chat = fail
    for attempt in range(5):
        now = sub.next_run_at + 1
        assert await plugin._tick_radar() == "research"
        await _wait_bg(plugin)
        assert not events and len(plugin._planner_results) == int(attempt == 4)
    assert not sub.enabled
    # Reconfiguration can happen in the same clock tick and keep the same owner.
    if change in {"paused", "resumed"}:
        plugin.radar.toggle("research", enabled=change == "resumed", now=now)
    elif change == "replaced":
        plugin.radar.upsert(
            topic_key="research", goal="其他调研", planner_owned=True, enabled=False, now=now
        )
    elif change == "deleted":
        plugin.radar.delete("research")
    plugin.client._connected = True
    for _ in range(2):
        plugin.client.welcome_payload = {"enabled": True}
        await plugin._ensure_state_loaded()
        assert not plugin._planner_results
    if change == "unchanged":
        (event,) = events
        assert event["event_type"] == "hands_task_failed"
        assert event["payload"]["auto_paused"] is True
        assert event["payload"]["consecutive_failures"] == 5
        assert event["payload"]["planner_owned"] is True
        assert "reply_scope" not in event["payload"] and "report_text" not in event
    else:
        assert not events


@pytest.mark.parametrize("revoked", ["disabled", "moved"])
async def test_hands_reconnect_discards_memo_after_radar_access_revoked(revoked):
    plugin, hermes, _, events = _make_plugin_with_fakes()
    chat = hermes.chat

    async def disconnect(*args, **kwargs):
        plugin.client._connected = False
        return await chat(*args, **kwargs)

    hermes.chat = disconnect
    await plugin._handle_subscribe_topic_action(
        {
            "origin": "planner",
            "arguments": {"topic_key": "research", "goal": "规划器调研", "run_immediately": True},
        }
    )
    await _wait_bg(plugin)
    assert plugin._planner_results
    if revoked == "disabled":
        plugin.client.module_enabled = False
    else:
        plugin.radar.upsert(topic_key="research", goal="新的订阅", reply_scope="onebot:40000")
    plugin.client._connected = True
    plugin.client.welcome_payload = {"enabled": plugin.client.module_enabled}
    await plugin._ensure_state_loaded()
    assert not events and not plugin._planner_results


@pytest.mark.parametrize("operation", ["create_session", "fork_session"])
@pytest.mark.parametrize("timing", ["offline", "reconnected", "lost_ack"])
async def test_hands_planner_setup_failure_returns_once_without_a_live_session(operation, timing):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    request = {"origin": "planner", "arguments": {"goal": "核对调研资料"}}
    if operation == "fork_session":
        source = await plugin._handle_dispatch_action(request)
        await _wait_bg(plugin)
        request["arguments"]["fork_from_task_id"] = source["details"]["task_id"]
        events.clear()

    async def reconnect():
        plugin.client._connected = True
        plugin.client.welcome_payload = {"enabled": True}
        await plugin._ensure_state_loaded()

    async def fail(*args, **kwargs):
        plugin.client._connected = False
        if timing == "reconnected":
            await reconnect()
        raise HermesClientError("hermes_unreachable", "test")

    setattr(hermes, operation, fail)
    plugin.client.emit_world_event.reset_mock()
    if timing == "lost_ack":
        plugin.client.emit_world_event.side_effect = PluginRpcError("plugin_disconnected")
    result = await plugin._handle_dispatch_action(request)
    await _wait_bg(plugin)
    tid = result["details"]["task_id"]
    assert tid not in plugin.store.active_tasks
    assert tid not in plugin._task_locks
    if timing != "reconnected":
        plugin.client.emit_world_event.assert_not_awaited()
    await reconnect()
    await reconnect()
    assert not plugin._planner_results and kv[STATE_KV_KEY] == plugin.store.export_dict()
    plugin.client.emit_world_event.assert_awaited_once()
    memo = plugin.client.emit_world_event.await_args.kwargs
    assert memo["business_key"] == f"hands:fail:{tid}:{plugin.store.run_seq}"
    assert memo["event_type"] == "hands_task_failed" and memo["write_ledger"]
    assert memo["payload"] == {
        "task_id": tid,
        "mode": "task",
        "error": "hermes_unreachable",
        "not_submitted": True,
        "planner_owned": True,
        "due_at": plugin.store.recent_completed[0].finished_at,
    }
    assert not {"failed_setup", "report_text", "owner_recap"} & memo.keys()
    assert "未提交执行" in memo["summary"]
    (latest, *_) = (await plugin._rpc_tasks_list({}))["recent_completed"]
    assert latest["not_submitted"] and not latest.get("result_unconfirmed")


@pytest.mark.parametrize(
    "case", ["owner", "admin", "moved", "unverified", "disabled", "expired", "reused", "replaced"]
)
async def test_hands_setup_failure_never_infers_planner_ownership_from_absence(case):
    plugin, hermes, kv, events = _make_plugin_with_fakes()
    request = {"origin": "planner", "arguments": {"goal": "核对调研资料"}}
    if case == "owner":
        request.update(origin="owner_chat", reply_scope="owner:20000")
    elif case == "admin":
        request.update(origin="admin")
    now = 1_750_000_000.0
    plugin._clock = lambda: now

    async def fail(*args, **kwargs):
        plugin.client._connected = False
        (ticket,) = plugin.store.active_tasks.values()
        if case == "moved":
            ticket.reply_scope = "owner:20000"
        elif case == "unverified":
            ticket.scope_verified = False
        elif case == "disabled":
            await plugin._on_switch(False)
            await plugin._on_switch(True)
        raise HermesClientError("hermes_unreachable", "test")

    hermes.create_session = fail
    result = await plugin._handle_dispatch_action(request)
    await _wait_bg(plugin)
    tid = result["details"]["task_id"]
    if case == "expired":
        now += plugin.store.task_ttl_seconds
    elif case == "reused":
        plugin.store.register_task(
            task_id=tid,
            title="另一工单",
            hermes_session_id="new",
            model_tier="standard",
            model="test",
            planner_owned=True,
            now=now,
        )
    elif case == "replaced":
        kv[STATE_KV_KEY] = {**kv[STATE_KV_KEY], "run_seq": 100}
    plugin.client._connected = True
    plugin.client.welcome_payload = {"enabled": True}
    await plugin._ensure_state_loaded()
    assert not plugin._planner_results and not events


async def test_hands_ambiguous_send_is_not_replayed_or_counted_as_hermes_failure():
    plugin, _, kv, _ = _make_plugin_with_fakes()
    plugin.client.emit_world_event.side_effect = PluginRpcError("plugin_disconnected")
    await plugin._handle_dispatch_action({"origin": "planner", "arguments": {"goal": "研究新任务"}})
    await _wait_bg(plugin)
    plugin.client.welcome_payload = {"enabled": True}
    await plugin._ensure_state_loaded()
    plugin.client.emit_world_event.assert_awaited_once()
    assert kv[STATE_KV_KEY]["active_tasks"][0]["status"] == "idle"
    assert [r["ok"] for r in kv[STATE_KV_KEY]["recent_completed"]] == [True]


@pytest.mark.parametrize("failed_key", [STATE_KV_KEY, STATE_RADAR_KV_KEY])
async def test_hands_failed_restore_blocks_writes_until_retry(failed_key):
    plugin, hermes, kv, _ = _make_plugin_with_fakes()
    radar = TopicRadarStore()
    radar.upsert(topic_key="existing", goal="原订阅", reply_scope="owner:20000")
    kv[STATE_RADAR_KV_KEY] = radar.export_dict()
    kv[STATE_KV_KEY] = {"version": 1, "run_seq": 7, "active_tasks": [], "topics": []}

    def read(key):
        if key == failed_key:
            raise PluginRpcError("plugin_rpc_timeout")
        return kv[key]

    plugin.client.state_get.side_effect = read
    await plugin._on_connect()
    try:
        for handler, params in (
            (plugin._handle_dispatch_action, {"arguments": {"goal": "研究新任务"}}),
            (plugin._handle_subscribe_topic_action, {"topic_key": "other", "goal": "跟进动态"}),
            (plugin._rpc_topics_upsert, {"topic_key": "other", "goal": "跟进动态"}),
            (plugin._rpc_topics_delete, {"topic_key": "existing"}),
            (plugin._rpc_tasks_close, {"task_id": "h_old"}),
        ):
            with pytest.raises(PluginRpcError, match="hands_unavailable"):
                await handler(params)
        assert not plugin._state_loaded and plugin.store.run_seq == 0
        assert not plugin.radar.topics and not hermes.created
        plugin.client.state_set.assert_not_awaited()

        # No reconnect is needed when the host starts answering again.
        plugin.client.state_get.side_effect = kv.get
        if failed_key == STATE_RADAR_KV_KEY:
            assert await plugin._tick_radar(now=radar.topics["existing"].next_run_at - 1) is None
            assert plugin._state_loaded
        await plugin._rpc_topics_upsert({"topic_key": "other", "goal": "跟进动态"})
        assert plugin._state_loaded and plugin.store.run_seq == 7
        assert {t["topic_key"] for t in kv[STATE_RADAR_KV_KEY]["topics"]} == {"existing", "other"}
    finally:
        await plugin.stop()


@pytest.mark.sqlite_durable
@pytest.mark.parametrize("capacity", [5, 20])
async def test_hands_busy_history_preserves_session_and_audience_on_reconnect(dm, capacity):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    hermes = _FakeHermesClient()
    hermes.chat = AsyncMock(
        side_effect=lambda sid, *_args, **_kwargs: HermesChatResult(
            session_id=sid, content="进展" * 200, model="gemini-4-hydrogen"
        )
    )

    async def dispatch(plugin, message, **args):
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="hands.dispatch",
                arguments_json=json.dumps(
                    {"goal": "跟进本周量化研究进展", "title": "量化研究周汇总", **args}
                ),
            ),
            context_message=message,
        )
        await _wait_bg(plugin)

    owner = dm.target()
    async with _connected_hands(dm, token, hermes, capacity=capacity) as plugin:
        if capacity == 5:
            # Five topics, nine runs, then one verified task. Untrimmed this
            # crosses the host's 16 KiB limit only after the last result arrives.
            for i in range(9):
                await dispatch(plugin, owner, mode="topic", topic_key=f"arxiv-weekly-{i % 5}")
        else:
            # At maximum configured capacity, even routes and IDs without
            # any summaries need the larger Hands-only allowance.
            for i in range(19):
                prior = plugin.store.register_task(
                    task_id=f"h_seed{i:02d}",
                    title="量化研究汇总" * 6,
                    hermes_session_id=f"hs_{i:036d}",
                    model_tier="standard",
                    model="gemini-4-hydrogen",
                    now=dm.clock(),
                    status="idle",
                    reply_scope="boundowner:" + "f" * 64 if i else "",
                    planner_owned=not i,
                )
                prior.last_summary = "🧪" * 260
                plugin.store.record_completed(
                    task_id=prior.task_id,
                    title=prior.title,
                    mode="task",
                    ok=True,
                    now=dm.clock(),
                    summary='🧪"' * 130,
                    model=prior.model,
                )
            for i in range(20):
                plugin.store.record_topic_run(
                    topic_key=f"arxiv-weekly-{i:02d}",
                    title="跟踪专题关键进展" * 5,
                    summary="🌐" * 260,
                    model="gemini-4-hydrogen",
                    now=dm.clock(),
                    reply_scope="onebot:40000",
                )
        await dispatch(plugin, owner, mode="task")
        tid = plugin.client.emit_world_event.await_args.args[1]["task_id"]
        task = plugin.store.active_tasks[tid]
        assert task.turns == 1 and task.hermes_session_id
        saved = await plugin.client.state_get(STATE_KV_KEY)
        size = len(json.dumps(saved, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        if capacity == 5:
            assert size <= _LEGACY_KV_VALUE_BYTES
            assert saved["recent_completed"][0]["summary"] == task.last_summary
        else:
            assert _LEGACY_KV_VALUE_BYTES < size <= _MAX_KV_VALUE_BYTES
        assert len(saved["recent_completed"]) == 10
        assert len(saved["recent_completed"][-1]["summary"]) < 260
        assert len(plugin.store.recent_completed[-1].summary) == 260
        paths = {k: v.state_path for k, v in plugin.store.topics.items()}
        seq = plugin.store.run_seq
        ids = set(plugin.store.active_tasks)

    async with _connected_hands(dm, token, hermes, capacity=capacity) as restored:
        assert restored.store.run_seq == seq
        assert set(restored.store.active_tasks) == ids
        assert {k: v.state_path for k, v in restored.store.topics.items()} == paths
        if capacity == 20:
            assert restored.store.active_tasks["h_seed00"].planner_owned
        rec = restored.store.active_tasks[tid]
        assert rec.scope_verified and rec.reply_scope == "owner:20000"
        assert rec.hermes_session_id == task.hermes_session_id
        assert rec.last_summary == task.last_summary
        hermes.chat.reset_mock()
        group = owner.model_copy(update={"kind": "group", "conversation_id": "40000"})
        await dispatch(restored, group, resume_task_id=tid)
        hermes.chat.assert_not_awaited()
        await dispatch(restored, owner, resume_task_id=tid)
        assert hermes.chat.await_count == 1
        assert hermes.chat.await_args.args[0] == task.hermes_session_id
        assert rec.turns == 2 and restored.store.run_seq == seq + 1
        assert restored.client.emit_world_event.await_args.args[1]["reply_scope"] == "owner:20000"


async def test_hands_followup_timeout_does_not_label_previous_success_as_current():
    plugin, hermes, _, events = _make_plugin_with_fakes()
    request = {"origin": "owner_chat", "reply_scope": "owner:20000"}
    result = await plugin._handle_dispatch_action({**request, "arguments": {"goal": "查阅论文"}})
    await _wait_bg(plugin)
    task_id = result["details"]["task_id"]
    previous = plugin.store.active_tasks[task_id].last_summary
    assert previous
    hermes.next_error = HermesClientError("hermes_bad_response")
    await plugin._handle_dispatch_action(
        {**request, "arguments": {"goal": "继续查阅", "resume_task_id": task_id}}
    )
    await _wait_bg(plugin)
    assert events[-1]["payload"]["result_unconfirmed"] is True
    assert "结果未确认" in events[-1]["summary"]
    ctx = await plugin._rpc_context_read({"audience": "owner_private"})
    assert ctx["recent_hands_results"][0]["result_unconfirmed"] is True
    for i in range(2):
        plugin.store.record_completed(
            task_id=f"other{i}", title="另一个任务", mode="oneshot", ok=True, now=plugin._clock()
        )
    ctx = await plugin._rpc_context_read({"audience": "owner_private"})
    (current,) = ctx["active_hands_tasks"]
    assert current["status"] == "unconfirmed" and not current.get("summary")
    (listed,) = (await plugin._handle_list_tasks_action({}))["details"]["active_tasks"]
    assert listed["result_unconfirmed"] is True and not listed.get("last_summary")
    assert plugin.store.active_tasks[task_id].last_summary == previous
    assert await plugin._rpc_context_read({"audience": "public"}) == {}


def test_radar_schedule_edits_preserve_last_run_error_until_a_new_result():
    radar = TopicRadarStore()
    radar.upsert(topic_key="papers", goal="检索论文")
    radar.record_success("papers", updated=True, summary="之前的结果")
    for _ in range(5):
        sub, paused = radar.record_failure("papers", error="hermes_timeout")
    assert paused and not sub.enabled
    sub = radar.toggle("papers", enabled=True)
    assert sub.consecutive_failures == 0 and sub.last_error == "hermes_timeout"
    sub = radar.upsert(topic_key="papers", goal="检索论文", run_time="12:00")
    assert sub.last_error == "hermes_timeout"
    restored = TopicRadarStore()
    restored.load_from_dict(radar.export_dict())
    assert restored.context_items()[0]["last_status"] == "unconfirmed"
    sub = restored.record_success("papers", updated=False)
    assert not sub.last_error and restored.context_items()[0]["last_status"] == "no_update"


def test_hands_radar_run_metadata_does_not_block_schedule_edits():
    radar = TopicRadarStore()
    now = 1798656798.33813
    for i in range(12):
        radar.upsert(
            topic_key=f"watch-{i:02d}",
            goal="研" * 230,
            reply_scope="boundowner:" + "a" * 64,
            now=now,
        )
    for i, key in enumerate(radar.topics):
        radar.record_success(
            key, updated=True, summary="研" * 240, content_hash=f"{i:024d}", now=now + 1
        )
    saved = radar.export_dict()
    assert (
        MAX_RADAR_KV_BYTES
        < len(json.dumps(saved, ensure_ascii=False).encode())
        < _MAX_KV_VALUE_BYTES
    )
    restored = TopicRadarStore()
    restored.load_from_dict(saved)
    for store in (radar, restored):
        sub = store.upsert(topic_key="watch-01", goal="研" * 230, run_time="12:00", now=now + 100)
        assert sub.run_time == "12:00" and sub.last_content_hash == f"{1:024d}"
        assert sub.reply_scope == "boundowner:" + "a" * 64
        with pytest.raises(ValueError, match="KV storage budget"):
            store.upsert(topic_key="watch-01", goal="研" * 780, now=now + 101)


def test_hands_radar_budget_still_holds_after_all_subscriptions_report_results():
    radar = TopicRadarStore()
    now = 1_794_628_800.0
    for i in range(12):
        radar.upsert(
            topic_key=f"watch-{i:02d}",
            goal="进" * 200,
            reply_scope="owner:20000" if i else "",
            planner_owned=not i,
            now=now,
        )
    for i, key in enumerate(radar.topics):
        radar.record_success(
            key, updated=True, summary="进" * 240, content_hash=f"{i:024d}", now=now + 100
        )
    saved = radar.export_dict()
    assert len(json.dumps(saved, ensure_ascii=False).encode("utf-8")) <= MAX_RADAR_KV_BYTES
    restored = TopicRadarStore()
    restored.load_from_dict(saved)
    assert restored.topics.keys() == radar.topics.keys()
    for key, sub in radar.topics.items():
        assert len(sub.last_summary) == 240
        actual = restored.topics[key]
        assert actual.reply_scope == sub.reply_scope and actual.planner_owned == sub.planner_owned
        assert (
            actual.next_run_at == sub.next_run_at
            and actual.last_content_hash == sub.last_content_hash
        )
        assert actual.goal == sub.goal

    # A run-time edit must not require a restart to compact the summaries.
    for store in (radar, restored):
        old = store.topics["watch-01"]
        edited = store.upsert(
            topic_key=old.topic_key, goal=old.goal, run_time="12:00", now=now + 110
        )
        assert edited.run_time == "12:00" and edited.goal == "进" * 200
        assert edited.last_content_hash == f"{1:024d}"
        assert (
            len(json.dumps(store.export_dict(), ensure_ascii=False).encode()) <= MAX_RADAR_KV_BYTES
        )


@pytest.mark.parametrize("ref", ["resume_task_id", "fork_from_task_id", "task_id"])
@pytest.mark.parametrize(
    "source, destination",
    [
        ("owner:20000", "onebot:40000"),
        ("boundowner:sample", "onebot:40000"),
        ("onebot:50000", "onebot:40000"),
        ("onebot:40000", "owner:20000"),
        ("owner:20000", ""),
        ("", "onebot:40000"),
    ],
)
async def test_hands_task_actions_are_bound_to_the_origin_chat(ref, source, destination):
    plugin, hermes, kv, emitted = _make_plugin_with_fakes()
    created = await plugin._handle_dispatch_action(
        {
            "arguments": {"mode": "task", "title": "原会话标题", "goal": "研究甲"},
            "reply_scope": source,
        }
    )
    await _wait_bg(plugin)
    tid = created["details"]["task_id"]
    plugin.store.load_from_dict(kv[STATE_KV_KEY])
    before = plugin.store.export_dict()
    params = {"origin": "owner_chat", "reply_scope": destination, "arguments": {ref: tid}}
    if ref == "task_id":
        result = await plugin._handle_close_task_action(params)
    else:
        params["arguments"]["goal"] = "追问"
        result = await plugin._handle_dispatch_action(params)
    await _wait_bg(plugin)
    assert result["status"] == "gated_skip"
    assert "原会话标题" not in str(result)
    assert plugin.store.export_dict() == before
    assert len(hermes.chats) == len(emitted) == 1
    assert not hermes.forked and not hermes.archived


@pytest.mark.parametrize("scope", ["onebot:40000", "owner:20000", "boundowner:sample"])
async def test_hands_task_actions_still_work_from_the_same_chat(scope):
    plugin, hermes, _, emitted = _make_plugin_with_fakes()
    context = {"origin": "owner_chat", "reply_scope": scope}
    created = await plugin._handle_dispatch_action(
        {**context, "arguments": {"mode": "task", "goal": "研究甲"}}
    )
    await _wait_bg(plugin)
    tid = created["details"]["task_id"]
    plugin.store.load_from_dict(plugin.store.export_dict())
    for key in ("resume_task_id", "fork_from_task_id"):
        result = await plugin._handle_dispatch_action(
            {**context, "arguments": {key: tid, "goal": "补充细节"}}
        )
        assert result["status"] == "done"
        await _wait_bg(plugin)
    assert len(hermes.chats) == 3 and len(hermes.forked) == 1
    assert all(event["payload"]["reply_scope"] == scope for event in emitted)
    closed = await plugin._handle_close_task_action({**context, "arguments": {"task_id": tid}})
    assert closed["status"] == "done"


async def test_old_reassigned_session_cannot_be_reused_or_named_in_a_group():
    plugin, hermes, _, emitted = _make_plugin_with_fakes()
    # Older clients replaced reply_scope on resume, retaining the original
    # title, workspace and Hermes session even after moving into a group.
    saved = {
        "version": 1,
        "active_tasks": [
            {
                "task_id": "h_old",
                "title": "PRIVATE_TITLE",
                "hermes_session_id": "private_session",
                "reply_scope": "onebot:40000",
                "turns": 2,
                "expires_at": plugin._clock() + 3600,
            }
        ],
    }
    plugin.store.load_from_dict(saved)
    plugin.store.load_from_dict(plugin.store.export_dict())
    context = {"origin": "owner_chat", "reply_scope": "onebot:40000"}
    for handler, args in (
        (plugin._handle_dispatch_action, {"goal": "继续调研", "resume_task_id": "h_old"}),
        (plugin._handle_dispatch_action, {"goal": "分叉调研", "fork_from_task_id": "h_old"}),
        (plugin._handle_close_task_action, {"task_id": "h_old"}),
    ):
        result = await handler({**context, "arguments": args})
        await _wait_bg(plugin)
        assert result["status"] == "gated_skip" and "PRIVATE_TITLE" not in str(result)
    assert not hermes.chats and not hermes.forked and not emitted
    assert (await plugin._rpc_tasks_close({"task_id": "h_old"}))["status"] == "done"


async def test_close_during_dispatch_cannot_leave_an_untracked_job(monkeypatch):
    plugin, _, _, emitted = _make_plugin_with_fakes()
    started, release = asyncio.Event(), asyncio.Event()
    save = plugin._persist_state

    async def delay_save():
        started.set()
        await release.wait()
        await save()

    monkeypatch.setattr(plugin, "_persist_state", delay_save)
    context = {"origin": "owner_chat", "reply_scope": "owner:20000"}
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        sending = group.create_task(
            plugin._handle_dispatch_action({**context, "arguments": {"goal": "继续研究"}})
        )
        await started.wait()
        [task_id] = plugin._pending_dispatches
        result = await plugin._handle_close_task_action(
            {**context, "arguments": {"task_id": task_id}}
        )
        assert result["reason"] == "task_dispatching"
        release.set()
    await _wait_bg(plugin)
    assert sending.result()["status"] == "done" and len(emitted) == 1
    assert task_id in plugin.store.active_tasks


@pytest.mark.parametrize("mode", ["oneshot", "topic", "radar"])
async def test_close_cannot_cancel_temporary_runs_or_clean_their_inbox(monkeypatch, mode):
    plugin, hermes, _, emitted = _make_plugin_with_fakes()
    started, release = asyncio.Event(), asyncio.Event()
    chat = hermes.chat

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return await chat(*args, **kwargs)

    monkeypatch.setattr(hermes, "chat", delayed)
    scope = "owner:20000"
    if mode == "radar":
        plugin.radar.upsert(topic_key="demo", goal="更新研究", reply_scope=scope)
        await plugin._rpc_topics_run_now({"topic_key": "demo"})
    else:
        await plugin._handle_dispatch_action(
            {
                "origin": "owner_chat",
                "reply_scope": scope,
                "arguments": {
                    "mode": mode,
                    "goal": "更新研究",
                    "topic_key": "demo" if mode == "topic" else "",
                },
            }
        )
    try:
        await asyncio.wait_for(started.wait(), 2)
        [(run_id, task)] = plugin._bg_tasks.items()
        result = await plugin._handle_close_task_action(
            {
                "arguments": {"task_id": run_id},
                "origin": "owner_chat",
                "reply_scope": "onebot:40000",
            }
        )
        assert result["reason"] == "task_not_found"
        assert not task.done() and plugin._bg_tasks[run_id] is task
    finally:
        release.set()
        await _wait_bg(plugin)
    assert len(emitted) == 1 and emitted[0]["payload"]["reply_scope"] == scope


async def test_planner_cannot_repurpose_directed_tasks_or_topics():
    plugin, hermes, _, emitted = _make_plugin_with_fakes()
    directed = {"origin": "owner_chat", "reply_scope": "onebot:40000"}
    created = await plugin._handle_dispatch_action(
        {**directed, "arguments": {"mode": "task", "goal": "群聊任务"}}
    )
    await _wait_bg(plugin)
    tid = created["details"]["task_id"]
    topic = {"topic_key": "news"}
    await plugin._handle_subscribe_topic_action(
        {**directed, "arguments": {**topic, "goal": "公开专题"}}
    )
    for handler, args in (
        (plugin._handle_dispatch_action, {"resume_task_id": tid, "goal": "私有内容"}),
        (plugin._handle_dispatch_action, {"fork_from_task_id": tid, "goal": "私有内容"}),
        (plugin._handle_close_task_action, {"task_id": tid}),
        (plugin._handle_subscribe_topic_action, {**topic, "goal": "私有内容"}),
        (plugin._handle_run_topic_action, {**topic, "override_goal": "私有内容"}),
        (plugin._handle_unsubscribe_topic_action, topic),
    ):
        result = await handler({"origin": "planner", "arguments": args})
        await _wait_bg(plugin)
        assert result["reason"] == "reply_scope_mismatch"
    assert tid in plugin.store.active_tasks
    assert plugin.radar.topics["news"].goal == "公开专题"
    assert len(hermes.chats) == len(emitted) == 1
    for goal in ("自主研究", "更新目标"):
        result = await plugin._handle_subscribe_topic_action(
            {"origin": "planner", "arguments": {"topic_key": "personal", "goal": goal}}
        )
        assert result["status"] == "done"
    assert plugin.radar.topics["personal"].reply_scope == ""


def _register_hands_proxy(svc, plugin, monkeypatch, *, legacy=False):
    bus = svc.plugin_bus
    hello, scopes, platforms, capabilities = bus._validate_hello(
        plugin.client.hello_payload(), {"allowed_scopes": ["actions", "sensors"]}, plugin_id="hands"
    )
    session = SimpleNamespace(
        plugin_id="hands", scopes=scopes, ready=True, closed=False, proxy=None, node_region="KR"
    )
    actions, _ = bus._build_actions(session, hello.actions)
    session.proxy = RemoteModuleProxy(
        svc.s,
        bus,
        session,
        plugin_id="hands",
        display_name=hello.display_name,
        description=hello.description,
        scopes=scopes,
        node_region="KR",
        actions=actions,
        thinking_scenes=(),
        chat_platforms=platforms,
        capabilities=capabilities,
    )
    svc.modules.register(session.proxy)
    calls = []

    async def rpc(_session, method, params, **kwargs):
        if method == "action.run":
            calls.append(params["action"])
            result = await plugin.client._actions[params["action"]].handler(params)
        elif method == "context.read":
            if legacy:
                params = {k: v for k, v in params.items() if k != "audience"}
            result = await plugin._rpc_context_read(params)
        else:
            result = await plugin._rpc_sensor_read(params)
        return {"ok": True, "result": result}

    monkeypatch.setattr(bus, "_rpc", rpc)
    return calls


@pytest.mark.parametrize(
    ("kind", "uid", "allowed"),
    [
        ("group", "20000", False),
        ("group", "30000", False),
        ("private", "30000", False),
        ("private", "20000", True),
    ],
)
async def test_owner_only_query_cannot_bypass_chat_context_guard(
    settings, store, message, monkeypatch, kind, uid, allowed
):
    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    plugin, *_ = _make_plugin_with_fakes()
    await plugin._handle_dispatch_action(
        {
            "origin": "owner_chat",
            "reply_scope": "owner:20000",
            "arguments": {"mode": "task", "title": "PRIVATE_TITLE", "goal": "PRIVATE_RESULT"},
        }
    )
    await _wait_bg(plugin)
    calls = _register_hands_proxy(svc, plugin, monkeypatch)
    query = "hands.list_tasks"
    svc.ai.intent = RouteDecision(module_query=query)
    msg = message.model_copy(
        update={
            "kind": kind,
            "user_id": uid,
            "conversation_id": "40000" if kind == "group" else uid,
            "text": "查一下现在后台的工单和结果",
        }
    )
    try:
        assert await svc.accept(msg) == "accepted"
        await svc.process(await store.claim())
        screen = next(c for c in svc.ai.calls if c[0] == "screen")
        assert (query in screen[3].get("module_queries", {})) is allowed
        payload = next(c[1] for c in svc.ai.calls if c[0] == "generate")
        for omit in (None, "module_context", "module_query_result"):
            actual = assemble_chat_input(
                {k: v for k, v in payload.items() if k != omit}, msg, settings
            )
            assert ("PRIVATE_TITLE" in actual) is allowed
            assert ("PRIVATE_RESULT" in actual) is allowed
        if not allowed:
            assert (await svc.life_engine.query(query, message=msg)).status == "gated_skip"
        assert calls == ([query] if allowed else [])
    finally:
        await svc.stop()


@pytest.mark.parametrize(
    "scope, legacy", [("onebot:40000", False), ("owner:20000", False), ("owner:20000", True)]
)
async def test_planner_can_use_hands_after_previous_results(
    dm, message, monkeypatch, scope, legacy
):
    svc = dm.service
    plugin, _, kv, _ = _make_plugin_with_fakes()
    _register_hands_proxy(svc, plugin, monkeypatch, legacy=legacy)
    await plugin._handle_dispatch_action(
        {
            "origin": "owner_chat",
            "reply_scope": scope,
            "arguments": {"mode": "oneshot", "goal": "RESULT_MARKER"},
        }
    )
    await _wait_bg(plugin)
    plugin.store.load_from_dict(kv[STATE_KV_KEY])
    dm.time[0] += 30 * 86400
    owner = await svc.modules.context_data(limit=4, now=dm.clock(), message=message)
    assert "RESULT_MARKER" in owner["module_context"]["hands"]
    fake = setup_model(
        dm,
        intents=[
            {
                "action_name": "hands.dispatch",
                "arguments_json": json.dumps({"goal": "调研公开论文"}),
                "target_scope": "",
                "intent_note": "看看近期论文",
                "delay_minutes": 10,
            }
        ],
    )
    result = await svc.life_engine.trigger_plan_once()
    prompt = fake.calls[0][1]
    assert "活跃工单" in prompt["module_sensors"]["hands"]
    assert ("RESULT_MARKER" in str(prompt)) is legacy
    # An older plugin may ignore the audience and return full private history.
    # The planner must continue to restrict its output in that case.
    assert ("hands.dispatch" in {a["name"] for a in prompt["available_actions"]}) is not legacy
    assert result["intents_enqueued"] == int(not legacy)


@pytest.mark.parametrize(
    "mode,failed",
    [
        ("task", False),
        ("oneshot", True),
        ("topic", False),
        ("radar", False),
        ("radar_now", True),
        ("radar_paused", True),
    ],
)
async def test_planner_hands_result_survives_restart_and_only_planner_can_consume(dm, mode, failed):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    token, _ = await bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    pipe = _BiPipe(bus, "hands")
    hermes = _FakeHermesClient()
    plugin = HandsPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin", token=token, hermes_client=hermes, clock=dm.clock
    )
    plugin.client._connect_factory = pipe.connect_factory
    marker = "hermes_timeout" if failed else "RESULT_MARKER_PRIVATE"
    if failed:
        hermes.next_error = HermesClientError(marker, "timeout")
    else:
        hermes.chat = AsyncMock(
            return_value=HermesChatResult(
                session_id="hs_1", content=marker, model="mock", provider="mock"
            )
        )
    await plugin.start()
    try:
        assert await plugin.client.wait_connected(timeout=2)
        await _wait_until(lambda: plugin._state_loaded)
        radar = mode.startswith("radar")
        args = {"goal": "跟进公开论文"}
        if radar or mode == "topic":
            args["topic_key"] = "research"
        if radar:
            args.update(
                schedule_kind="interval", interval_minutes=60, run_immediately=mode == "radar_now"
            )
        else:
            args["mode"] = mode
        setup_model(
            dm,
            intents=[
                {
                    "action_name": "hands.subscribe_topic" if radar else "hands.dispatch",
                    "arguments_json": json.dumps(args),
                    "target_scope": "",
                    "intent_note": "看看近期论文",
                    "delay_minutes": 10,
                }
            ],
        )
        assert (await svc.life_engine.trigger_plan_once())["intents_enqueued"] == 1
        dm.time[0] += 660
        svc.life_engine.wakeup.clear()
        assert (await svc.life_engine.tick_gatekeeper_once(now=dm.clock()))["executed"] == 1
        if mode in ("radar", "radar_paused"):
            plugin.radar.load_from_dict(await plugin.client.state_get(STATE_RADAR_KV_KEY))
            if mode == "radar":
                # Admin and scheduler receive the exact same Hermes text.
                # An inspection should not consume the planner's first update.
                status = await svc.modules.get("hands").call_custom_rpc(
                    "hands.topics.run_now", {"topic_key": "research", "force": True}
                )
                assert status["queued"]
                await _wait_bg(plugin)
                assert not plugin.radar.topics["research"].last_content_hash
            for _ in range(5 if failed else 1):
                dm.time[0] = plugin.radar.topics["research"].next_run_at + 1
                if failed:
                    hermes.next_error = HermesClientError(marker, "timeout")
                assert await plugin._tick_radar() == "research"
                await _wait_bg(plugin)
        await _wait_bg(plugin)

        # Real plugin.status and one-way world.event frames traverse the same connection.
        ts = dm.clock()
        ledger = svc.event_ledger
        await asyncio.wait_for(svc.life_engine.wakeup.wait(), timeout=3)
        (event,) = await ledger.read(now=ts, include_owner_private=True)
        assert event.source_module == event.target_module == "planner"
        assert event.visibility == "owner_private" and marker in event.summary
        assert event.event_type == (
            "hands_task_failed"
            if failed
            else "hands_topic_updated"
            if radar
            else "hands_task_completed"
        )
        assert not await plugin.client.ledger_consume(event.id)
        assert svc.life_engine.planner.next_plan_at <= ts + 1
        assert not await ledger.read(now=ts)
        assert not await dm.store.one("SELECT 1 FROM global_events WHERE source_module='hands'")
        group = dm.target().model_copy(update={"kind": "group", "conversation_id": "40000"})
        assert marker not in str(await svc.modules.context_data(limit=4, now=ts, message=group))
        assert marker not in str(await svc.automation_bridge.build_export_payload(now=ts))
        assert marker not in str(await svc.diary.public_digest(dm.local().date().isoformat()))

        svc.life_engine = LifeEngine(svc, clock=dm.clock)
        await svc.life_engine.initialize()
        dm.time[0] += 2
        fake = setup_model(dm, intents=[])
        fake.plan_json = json.dumps(
            {
                **json.loads(fake.plan_json),
                "mood": marker,
                "mood_longnick": marker,
                "ledger_consumes": [event.id if failed else event.dedupe_key],
            }
        )
        result = await svc.life_engine.trigger_plan_once(automatic=True)
        prompt = fake.calls[0][1]
        pending = prompt["pending_ledger_events"][0]
        assert marker in pending["summary"] and pending["is_due"]
        if mode == "radar_paused":
            assert pending["payload"]["auto_paused"] is True
            assert pending["payload"]["consecutive_failures"] == 5
        assert "hands.dispatch" not in {a["name"] for a in prompt["available_actions"]}
        assert result["mood"] == "calm"
        row = await svc.store.one(
            "SELECT status, consumed_by FROM event_ledger WHERE id=?", (event.id,)
        )
        assert tuple(row) == ("consumed", "planner")
    finally:
        await plugin.close()
        await pipe.shutdown()


async def test_hands_planner_ownership_must_come_from_the_envelope_and_survive_reload():
    plugin, hermes, kv, emitted = _make_plugin_with_fakes()
    admin = {"origin": "admin"}
    planner = {"origin": "planner"}
    for extra in ({"origin": "planner"}, {"planner_owned": True}):
        with pytest.raises(PluginRpcError, match="invalid_action_arguments"):
            await plugin._handle_dispatch_action({**admin, "arguments": {"goal": "调研", **extra}})

    created = await plugin._handle_dispatch_action({**planner, "arguments": {"goal": "自主调研"}})
    tid = created["details"]["task_id"]
    await _wait_bg(plugin)
    plugin.store.load_from_dict(kv[STATE_KV_KEY])
    await plugin._handle_dispatch_action(
        {**planner, "arguments": {"resume_task_id": tid, "goal": "继续调研"}}
    )
    await _wait_bg(plugin)
    assert len(emitted) == 2 and all(e["payload"]["planner_owned"] for e in emitted)
    kv[STATE_KV_KEY]["active_tasks"][0].pop("planner_owned")
    plugin.store.load_from_dict(kv[STATE_KV_KEY])
    topic = {"topic_key": "same"}
    await plugin._rpc_topics_upsert({**topic, "goal": "管理台专题"})
    for handler, args in (
        (plugin._handle_dispatch_action, {"resume_task_id": tid, "goal": "继续调研"}),
        (plugin._handle_dispatch_action, {"fork_from_task_id": tid, "goal": "分叉调研"}),
        (plugin._handle_close_task_action, {"task_id": tid}),
        (plugin._handle_subscribe_topic_action, {**topic, "goal": "改成自主调研"}),
        (plugin._handle_run_topic_action, topic),
        (plugin._handle_unsubscribe_topic_action, topic),
    ):
        assert (await handler({**planner, "arguments": args}))["reason"] == "reply_scope_mismatch"
    assert len(hermes.chats) == 2
    await plugin._rpc_topics_run_now(topic)
    await _wait_bg(plugin)
    assert "planner_owned" not in emitted[-1]["payload"]
    admin_path = emitted[-1]["payload"]["state_path"]
    await plugin._handle_dispatch_action(
        {**planner, "arguments": {**topic, "mode": "topic", "goal": "独立调研"}}
    )
    await _wait_bg(plugin)
    assert admin_path != emitted[-1]["payload"]["state_path"]
    assert "管理台专题" not in hermes.chats[-1][1]


async def test_hands_admin_run_and_legacy_subscription_do_not_notify_planner():
    plugin, _, kv, emitted = _make_plugin_with_fakes()
    topic = {"topic_key": "research"}
    await plugin._handle_subscribe_topic_action(
        {"origin": "planner", "arguments": {**topic, "goal": "自主专题"}}
    )
    await plugin._rpc_topics_run_now(topic)
    await _wait_bg(plugin)
    assert "planner_owned" not in emitted[-1]["payload"]
    old = kv[STATE_RADAR_KV_KEY]
    old["version"] = 1
    plugin.radar.load_from_dict(old)
    assert not plugin.radar.topics["research"].planner_owned


async def test_hands_private_result_has_no_legacy_or_public_fallback(dm, monkeypatch):
    svc = dm.service
    bus = svc.plugin_bus
    bus.clock = dm.clock
    session = SimpleNamespace(plugin_id="hands", scopes={"sensors"})
    frame = {
        "event_type": "hands_task_completed",
        "summary": "PRIVATE_MARKER",
        "business_key": "hands:done:h_private:1",
        "write_ledger": True,
    }
    for payload in (
        {},
        {"origin": "planner"},
        {"planner_owned": "true"},
        {"planner_owned": True, "reply_scope": "onebot:40000"},
    ):
        await bus._handle_world_event(session, {**frame, "payload": payload})
    assert not await svc.event_ledger.read(now=dm.clock(), include_owner_private=True)

    world = AsyncMock()
    remote = SimpleNamespace(
        world_enabled=True,
        owner_enabled=False,
        owner_client=lambda **kwargs: None,
        world_client=lambda: world,
    )
    monkeypatch.setattr(svc.event_ledger, "_memory_client", remote)
    recap = AsyncMock()
    monkeypatch.setattr(svc.memory_hub, "record_experience", recap)
    await bus._handle_world_event(
        session, {**frame, "payload": {"planner_owned": True}, "owner_recap": True}
    )
    assert recap.await_args.kwargs["visibility"] == "owner_private"
    world.post_ledger.assert_not_awaited()
    assert not await dm.store.one("SELECT 1 FROM global_events WHERE source_module='hands'")
    assert not await dm.store.one("SELECT 1 FROM event_ledger")


async def test_hands_topic_workspace_and_summary_follow_the_destination():
    plugin, hermes, kv, emitted = _make_plugin_with_fakes()
    key = "shared-key"
    for scope in ("owner:20000", "onebot:40000", "onebot:40000"):
        result = await plugin._handle_dispatch_action(
            {
                "origin": "owner_chat",
                "reply_scope": scope,
                "arguments": {"mode": "topic", "topic_key": key, "goal": "检查最新动态"},
            }
        )
        assert result["status"] == "done"
        await _wait_bg(plugin)
        if scope.startswith("owner:"):
            plugin.store.topics[key].last_summary = "PRIVATE_BRIEF"
            await plugin._persist_state()
            plugin.store.load_from_dict(kv[STATE_KV_KEY])
    paths = [event["payload"]["state_path"] for event in emitted]
    assert paths[0] != paths[1] == paths[2]
    assert "PRIVATE_BRIEF" not in hermes.chats[1][1]
    assert "[上轮简报]" in hermes.chats[2][1]
    for path, (_, prompt, _) in zip(paths, hermes.chats, strict=True):
        assert path in prompt
        assert "20000" not in path and "40000" not in path


async def test_legacy_group_radar_cannot_reuse_unattributed_history():
    plugin, hermes, _, emitted = _make_plugin_with_fakes()
    key = "legacy"
    sub = plugin.radar.upsert(
        topic_key=key, goal="观察新项目", title="PRIVATE_TITLE", reply_scope="onebot:40000"
    )
    plugin.radar.record_success(
        key, updated=True, summary="PRIVATE_BRIEF", content_hash="abc", now=1.0
    )
    old = plugin.radar.export_dict()
    old["version"] = 1
    plugin.radar.load_from_dict(old)
    restored = plugin.radar.topics[key]
    assert restored.next_run_at == sub.next_run_at and restored.goal == sub.goal
    assert not restored.last_content_hash
    await plugin._rpc_topics_run_now({"topic_key": key})
    await _wait_bg(plugin)
    assert "PRIVATE_" not in str(hermes.chats) + str(emitted)
    assert emitted[0]["payload"]["reply_scope"] == "onebot:40000"
    current = plugin.radar.export_dict()
    plugin.radar.load_from_dict(current)
    assert plugin.radar.topics[key].last_summary == restored.last_summary != ""


async def test_radar_is_bound_to_origin_and_admin_move_starts_fresh():
    plugin, hermes, _, _ = _make_plugin_with_fakes()
    key = "private-radar"
    plugin.radar.upsert(
        topic_key=key, goal="研究甲", title="PRIVATE_TITLE", reply_scope="owner:20000"
    )
    plugin.radar.record_success(key, updated=True, summary="PRIVATE_BRIEF", content_hash="abc")
    scope = {"origin": "owner_chat", "reply_scope": "onebot:40000"}
    for action, extra in (
        (plugin._handle_run_topic_action, {}),
        (plugin._handle_subscribe_topic_action, {"goal": "研究乙"}),
        (plugin._handle_unsubscribe_topic_action, {"action": "delete"}),
    ):
        result = await action({**scope, "arguments": {"topic_key": key, **extra}})
        assert result["status"] == "gated_skip"
        assert "PRIVATE_" not in str(result)
    assert plugin.radar.topics[key].reply_scope == "owner:20000"
    assert not hermes.chats
    await plugin._rpc_topics_upsert(
        {"topic_key": key, "goal": "研究乙", "reply_scope": "onebot:40000"}
    )
    assert "PRIVATE_" not in str(plugin.radar.topics[key].to_dict())
    assert plugin.radar.topics[key].last_content_hash == ""


@pytest.mark.asyncio
async def test_hands_plugin_oneshot_task_resume_handoff_fork_topic_and_close() -> None:
    plugin, hermes, kv, emitted = _make_plugin_with_fakes(max_turns_per_session=2)

    # 1. Oneshot mode: creates session, runs, emits ledger event, deletes session, does NOT linger.
    r1 = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {
                "goal": "查一下今天 Python 3.14 最新小版本号",
                "mode": "oneshot",
                "model_tier": "fast",
            }
        }
    )
    assert r1["status"] == "done"
    assert r1["details"]["model"] == "gemini-3.5-flash-lite"
    await _wait_bg(plugin)
    assert len(hermes.deleted) == 1
    assert len(plugin.store.active_tasks) == 0
    assert emitted[-1]["event_type"] == "hands_task_completed"
    assert emitted[-1]["write_ledger"] is True
    assert emitted[-1]["importance"] == "high"
    assert emitted[-1]["owner_recap"] is True

    # 2. Task mode: create -> resume same session -> 3rd turn triggers auto-handoff rollover!
    r2 = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {
                "goal": "调研 3D Blocking 相机求解最新论文",
                "title": "Blocking论文",
                "model_tier": "deep",
            }
        }
    )
    tid = r2["details"]["task_id"]
    await _wait_bg(plugin)
    assert tid in plugin.store.active_tasks
    first_sid = plugin.store.active_tasks[tid].hermes_session_id
    assert plugin.store.active_tasks[tid].turns == 1
    assert STATE_KV_KEY in kv

    # Turn 2: resumes same Hermes session.
    r3 = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {
                "goal": "重点看第 3 节实验设置",
                "resume_task_id": tid,
                "model_tier": "deep",
            }
        }
    )
    assert r3["details"]["resumed"] is True
    await _wait_bg(plugin)
    assert plugin.store.active_tasks[tid].hermes_session_id == first_sid
    assert plugin.store.active_tasks[tid].turns == 2

    # Turn 3: turns == max_turns_per_session (2) -> triggers handoff rollover into clean session!
    await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {
                "goal": "对比一下跟 VGGT 的误差",
                "resume_task_id": tid,
                "model_tier": "deep",
            }
        }
    )
    await _wait_bg(plugin)
    new_sid = plugin.store.active_tasks[tid].hermes_session_id
    assert new_sid != first_sid
    assert first_sid in hermes.archived
    assert plugin.store.active_tasks[tid].handoff_count == 1
    assert plugin.store.active_tasks[tid].turns == 1
    assert emitted[-1]["payload"]["did_handoff"] is True

    # 3. Self-heal on 404 when Hermes lost the session externally.
    hermes.fail_once_404_for.add(new_sid)
    await plugin._handle_dispatch_action(  # noqa: SLF001
        {"arguments": {"goal": "再补一张消融表", "resume_task_id": tid, "model_tier": "deep"}}
    )
    await _wait_bg(plugin)
    healed_sid = plugin.store.active_tasks[tid].hermes_session_id
    assert healed_sid != new_sid
    assert plugin.store.active_tasks[tid].handoff_count == 2

    # 4. Fork mode: branches an independent child task from existing active task.
    rf = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {
                "goal": "顺便支线查一下开源代码仓库",
                "fork_from_task_id": tid,
                "model_tier": "standard",
            }
        }
    )
    fork_tid = rf["details"]["task_id"]
    await _wait_bg(plugin)
    assert fork_tid != tid
    assert len(hermes.forked) == 1
    assert plugin.store.active_tasks[fork_tid].forked_from == tid

    # 5. Topic mode: fresh session backed by state.md, archives session immediately after run.
    rt = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {
                "goal": "拉取本周 ArXiv 视觉几何新论文",
                "mode": "topic",
                "topic_key": "arxiv-weekly",
            }
        }
    )
    assert rt["status"] == "done"
    await _wait_bg(plugin)
    assert "arxiv-weekly" in plugin.store.topics
    assert plugin.store.topics["arxiv-weekly"].run_count == 1
    assert plugin.store.topics["arxiv-weekly"].state_path.endswith("/topics/arxiv-weekly/state.md")
    assert any("state.md" in msg for _, msg, _ in hermes.chats)

    # 6. Explicit close_task archives Hermes session & removes active ticket.
    rc = await plugin._handle_close_task_action({"arguments": {"task_id": tid}})  # noqa: SLF001
    assert rc["status"] == "done"
    assert tid not in plugin.store.active_tasks
    assert healed_sid in hermes.archived

    # 7. list_tasks + sensor.read + context.read.
    listed = await plugin._handle_list_tasks_action({})  # noqa: SLF001
    assert listed["status"] == "done"
    assert len(listed["details"]["active_tasks"]) == 1
    sensor = await plugin._rpc_sensor_read({})  # noqa: SLF001
    assert "Hermes 双手在线" in sensor["summary"]
    ctx = await plugin._rpc_context_read({"limit": 4})  # noqa: SLF001
    assert ctx["active_hands_tasks"][0]["id"] == fork_tid
    assert "arxiv-weekly" in ctx["hands_topics"]


@pytest.mark.asyncio
async def test_hands_plugin_guardrails_and_failure_event() -> None:
    plugin, hermes, _kv, emitted = _make_plugin_with_fakes()

    # Sensitive goal blocked before ever hitting Hermes.
    blocked = await plugin._handle_dispatch_action(  # noqa: SLF001
        {"arguments": {"goal": "帮我用 AIzaSy1234567890abcdef1234567890 查数据"}}
    )
    assert blocked["status"] == "gated_skip"
    assert blocked["reason"] == "sensitive_goal_blocked"
    assert hermes.created == []

    # Topic without topic_key rejected.
    no_topic = await plugin._handle_dispatch_action(  # noqa: SLF001
        {"arguments": {"goal": "周报汇总", "mode": "topic"}}
    )
    assert no_topic["status"] == "gated_skip"
    assert no_topic["reason"] == "topic_key_required"

    # Upstream Hermes failure emits hands_task_failed ledger event cleanly.
    hermes.next_error = HermesClientError("hermes_busy", "rate limit")
    r_fail = await plugin._handle_dispatch_action(
        {"arguments": {"goal": "测试失败回流", "mode": "oneshot"}}
    )  # noqa: SLF001
    assert r_fail["status"] == "done"
    await _wait_bg(plugin)
    assert emitted[-1]["event_type"] == "hands_task_failed"
    assert emitted[-1]["write_ledger"] is True
    assert emitted[-1]["payload"]["error"] == "hermes_busy"


@pytest.mark.asyncio
async def test_kernel_action_prefix_schemas_and_owner_context_only_guard(settings: Any) -> None:
    # 1. Scoped prefix ownership & strict remote schema compilation.
    assert _SCOPED_ACTION_PREFIX_OWNERS["hands"] == "hands"
    dispatch_model = _build_action_args_model("hands.dispatch", DISPATCH_ACTION_SCHEMA)
    parsed = dispatch_model(goal="查一下最新文档")
    assert parsed.mode == "task"  # type: ignore[attr-defined]
    close_model = _build_action_args_model("hands.close_task", CLOSE_TASK_ACTION_SCHEMA)
    assert close_model(task_id="h_123456").delete_session is False  # type: ignore[attr-defined]

    # 2. RemoteModuleProxy owner_context_only guard blocks group/non-owner context leakage.
    fake_bus = SimpleNamespace(rpc_timeout=10.0)
    fake_bus._rpc = AsyncMock(  # noqa: SLF001
        return_value={
            "ok": True,
            "result": {"active_hands_tasks": [{"id": "h_abc", "title": "调研"}]},
        }
    )
    session = SimpleNamespace(
        plugin_id="hands",
        scopes=frozenset({"actions", "sensors"}),
        node_region="KR",
        ready=True,
        closed=False,
    )
    proxy = RemoteModuleProxy(
        settings,
        fake_bus,
        session,  # type: ignore[arg-type]
        plugin_id="hands",
        display_name="Hermes 世界双手",
        description="test",
        scopes=frozenset({"actions", "sensors"}),
        node_region="KR",
        actions=(),
        thinking_scenes=(),
        chat_platforms=(),
        capabilities=("context_data", "owner_context_only"),
    )

    # Older plugins may return private data despite the planner audience marker.
    planner_ctx = await proxy.context_data(limit=4, now=1000.0, message=None)
    assert fake_bus._rpc.await_args.args[2]["audience"] == "planner"
    assert "active_hands_tasks" in planner_ctx

    # Verified owner private chat allowed (conftest fixture: self_id=10000, owner_qq_id=20000).
    owner_msg = Message(
        platform="onebot",
        bot_id="10000",
        kind="private",
        conversation_id="20000",
        user_id="20000",
        text="",
        event_id="e1",
        created_at=1000.0,
        addressed=False,
    )
    owner_ctx = await proxy.context_data(limit=4, now=1000.0, message=owner_msg)
    assert fake_bus._rpc.await_args.args[2]["audience"] == "owner_private"
    assert "active_hands_tasks" in owner_ctx

    # Group chat blocked even when speaker is the owner!
    group_msg = Message(
        platform="onebot",
        bot_id="10000",
        kind="group",
        conversation_id="40000",
        user_id="20000",
        text="",
        event_id="e2",
        created_at=1000.0,
        addressed=False,
    )
    assert await proxy.context_data(limit=4, now=1000.0, message=group_msg) == {}

    # Non-owner private chat blocked!
    stranger_msg = Message(
        platform="onebot",
        bot_id="10000",
        kind="private",
        conversation_id="30000",
        user_id="30000",
        text="",
        event_id="e3",
        created_at=1000.0,
        addressed=False,
    )
    assert await proxy.context_data(limit=4, now=1000.0, message=stranger_msg) == {}


@pytest.mark.asyncio
async def test_group_direct_reply_scope_bridge_and_no_double_delivery(
    settings: Any, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hakimi import hands_bridge
    from hakimi.event_ledger import EventLedger
    from hakimi.life_rules import milestone_sharing
    from hakimi.modules.actions import Outcome
    from hakimi.service_owner_actions import _ServiceOwnerActionsMixin
    from hakimi.world_state import MilestoneEvent

    # 1. Plugin propagates reply_scope and keeps owner_recap=False for group-origin research.
    plugin, _hermes, _kv, emitted = _make_plugin_with_fakes()
    r_grp = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {"goal": "调研一下 2026 最火的开源 3D 工具", "mode": "oneshot"},
            "reply_scope": "onebot:40000",
        }
    )
    assert r_grp["status"] == "done"
    await _wait_bg(plugin)
    assert emitted[-1]["event_type"] == "hands_task_completed"
    assert emitted[-1]["payload"]["reply_scope"] == "onebot:40000"
    assert emitted[-1]["owner_recap"] is False

    # 2. milestone_sharing skips any event that already carries reply_scope (generic rule).
    rule = milestone_sharing(settings)
    for src_mod in ("hands", "other_plugin"):
        ev_direct = MilestoneEvent(
            id=f"ev_{src_mod}",
            source_module=src_mod,
            event_type="hands_task_completed",
            payload={"task_id": "ho_1", "reply_scope": "onebot:40000"},
            importance="high",
            created_at=1000.0,
        )
        assert rule.match(ev_direct) is None

    # 3. _resolve_verified_reply_scope permits authorized owner group/DM and blocks others.
    fake_mod = SimpleNamespace(
        inactive_reason=None,
        module_id="qq_social",
        normalize_recipient=lambda s: s,
        bot_id_for=lambda _p: "10000",
        chat_connected=lambda _p: True,
    )

    class _DummyService(_ServiceOwnerActionsMixin):
        def __init__(self) -> None:
            self.s = settings
            self.modules = SimpleNamespace(chat_platforms={"onebot": fake_mod})

    svc = _DummyService()
    owner_group_msg = Message(
        platform="onebot",
        bot_id="10000",
        kind="group",
        conversation_id="40000",
        user_id="20000",
        text="@bot 调研一下",
        event_id="g1",
        created_at=1000.0,
        addressed=True,
    )
    assert svc._resolve_verified_reply_scope(owner_group_msg) == "onebot:40000"  # noqa: SLF001

    stranger_group_msg = owner_group_msg.model_copy(update={"user_id": "30000"})
    assert svc._resolve_verified_reply_scope(stranger_group_msg) == ""  # noqa: SLF001

    unallowed_group_msg = owner_group_msg.model_copy(update={"conversation_id": "99999"})
    assert svc._resolve_verified_reply_scope(unallowed_group_msg) == ""  # noqa: SLF001

    owner_dm_msg = Message(
        platform="onebot",
        bot_id="10000",
        kind="private",
        conversation_id="20000",
        user_id="20000",
        text="帮我调研",
        event_id="p1",
        created_at=1000.0,
        addressed=True,
    )
    owner_dm_scope = svc._resolve_verified_reply_scope(owner_dm_msg)  # noqa: SLF001
    assert owner_dm_scope == "owner:20000"
    from hakimi.social_speak import resolve_social_message

    resolved_dm = resolve_social_message(svc, owner_dm_scope, event_id="dm1", created_at=1000.0)
    assert (
        resolved_dm is not None and resolved_dm.kind == "private" and resolved_dm.user_id == "20000"
    )

    # 4. hands_bridge delivers back to onebot:40000 and ACTUALLY consumes the real EventLedger row.
    real_ledger = EventLedger(settings, store, clock=lambda: 1050.0)
    posted = await real_ledger.post(
        "hands",
        "hands_task_completed",
        "Hermes 双手完成「开源3D工具」（工单 ho_1）",
        payload={"task_id": "ho_1", "reply_scope": "onebot:40000"},
        dedupe_key="hands:done:ho_1:1",
        visibility="public",
        now=1049.0,
    )
    assert posted.dedupe_key == "hands:done:ho_1:1"
    assert len(await real_ledger.read(include_owner_private=False, now=1050.0)) == 1

    captured_calls: list[tuple[Message, Any]] = []

    async def _fake_speak(service: Any, target_msg: Message, call: Any) -> Outcome:
        captured_calls.append((target_msg, call))
        return Outcome("done", "proactive_sent")

    monkeypatch.setattr(hands_bridge, "speak_proactive", _fake_speak)

    bg_tasks: list[asyncio.Task[Any]] = []
    live_svc = SimpleNamespace(
        s=settings,
        modules=SimpleNamespace(chat_platforms={"onebot": fake_mod}),
        store=store,
        event_ledger=real_ledger,
        background=lambda coro: bg_tasks.append(asyncio.create_task(coro)),
    )
    bus = SimpleNamespace(service=live_svc, s=settings, clock=lambda: 1050.0)
    await hands_bridge._hands_on_world_event(  # noqa: SLF001
        bus,
        SimpleNamespace(plugin_id="hands"),
        "hands_task_completed",
        {
            "task_id": "ho_1",
            "title": "开源3D工具",
            "mode": "oneshot",
            "reply_scope": "onebot:40000",
        },
        {"business_key": "hands:done:ho_1:1", "report_text": "【结论摘要】共有 3 个代表项目..."},
    )
    assert len(bg_tasks) == 1
    await asyncio.gather(*bg_tasks)
    assert len(captured_calls) == 1
    delivered_msg, delivered_call = captured_calls[0]
    assert delivered_msg.kind == "group"
    assert delivered_msg.conversation_id == "40000"
    assert delivered_call.ticket["action_type"] == "hands_direct_reply"
    assert delivered_call.ticket["direct_reply"] is True
    assert delivered_call.ticket["material_max_tokens"] == 900
    assert "公开群聊" in delivered_call.ticket["trigger_message"]
    assert "3 个代表项目" in delivered_call.evidence["payload"]["report"]
    # Real SQLite EventLedger row must be consumed (no double-prefix miss).
    assert await real_ledger.read(include_owner_private=False, now=1051.0) == []

    # 5. Also verify unprefixed business_key still consumes the canonical hands:<key> row.
    await real_ledger.post(
        "hands",
        "hands_task_completed",
        "Hermes 双手完成「私聊调研」（工单 h_2）",
        payload={"task_id": "h_2", "reply_scope": owner_dm_scope},
        dedupe_key="done:h_2:2",
        visibility="public",
        now=1052.0,
    )
    bg_tasks.clear()
    await hands_bridge._hands_on_world_event(  # noqa: SLF001
        bus,
        SimpleNamespace(plugin_id="hands"),
        "hands_task_completed",
        {
            "task_id": "h_2",
            "title": "私聊调研",
            "mode": "task",
            "reply_scope": owner_dm_scope,
        },
        {"business_key": "done:h_2:2", "report_text": "【结论摘要】私聊结论..."},
    )
    await asyncio.gather(*bg_tasks)
    dm_msg, dm_call = captured_calls[-1]
    assert dm_msg.kind == "private"
    assert dm_call.ticket["direct_reply"] is True
    assert "私聊口吻" in dm_call.ticket["trigger_message"]
    assert await real_ledger.read(include_owner_private=False, now=1053.0) == []

    # Even without the modern bus filter, private topic keys must never
    # reach the public world's remote ledger endpoint.
    remote = SimpleNamespace(is_remote=True, consume=AsyncMock())
    live_svc.event_ledger = remote
    bg_tasks.clear()
    await hands_bridge._hands_on_world_event(
        bus,
        SimpleNamespace(plugin_id="hands"),
        "hands_topic_updated",
        {
            "task_id": "h_3",
            "title": "私聊专题",
            "topic_key": "private-topic",
            "reply_scope": owner_dm_scope,
        },
        {"business_key": "hands:topic:private-topic:3", "report_text": "公开资料更新"},
    )
    await asyncio.gather(*bg_tasks)
    assert len(captured_calls) == 3
    remote.consume.assert_not_awaited()


def test_hands_package_init_avoids_eager_plugin_main_import() -> None:
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, plugins.hands; assert 'plugins.hands.plugin_main' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_file_reader_read_raw_attachment_guards_and_transports(
    settings: Any, store: Any, message: Message
) -> None:
    import base64

    from hakimi.file_reader import FileReader
    from hakimi.models import FileRef
    from hakimi.security import Rejected

    secret = settings.onebot_access_token.get_secret_value()
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"

    class _FakeTransport:
        def __init__(self, payloads: dict[str, dict[str, Any]]) -> None:
            self.payloads = payloads
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def call(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((action, params))
            if action in {"get_group_file_url", "get_private_file_url"}:
                raise Rejected("onebot_action_forbidden")
            return self.payloads[str(params["file_id"])]

    transport = _FakeTransport(
        {
            "fid-pdf": {"base64": base64.b64encode(pdf_bytes).decode("ascii")},
            "fid-secret-utf8": {
                "base64": base64.b64encode(f"token={secret}\n".encode()).decode("ascii")
            },
            "fid-secret-utf16": {
                "base64": base64.b64encode(f"key={secret}".encode("utf-16")).decode("ascii")
            },
            "fid-ssrf": {"file": "/etc/passwd", "url": "http://127.0.0.1/leak.txt"},
            "fid-big": {"base64": base64.b64encode(b"A" * 2048).decode("ascii")},
        }
    )

    class _FakeBus:
        def __init__(self) -> None:
            self.fetched: list[tuple[str, str, int]] = []

        async def fetch_plugin_media(self, ref_id: str, *, kind: str, max_bytes: int) -> bytes:
            self.fetched.append((ref_id, kind, max_bytes))
            return b"# clean markdown\nhello world\n"

    fake_bus = _FakeBus()
    reader = FileReader(settings, store, transport=transport, plugin_bus=fake_bus)

    # 1. Secret / dotfile / credential / executable / db filenames rejected BEFORE any fetch.
    for bad_name in (
        ".env",
        ".env.prod",
        ".env.local",
        "../../.env",
        "prod.env",
        "config.env.txt",
        "server.key",
        "tls.pem",
        "credentials.json",
        "auth.json",
        "id_rsa",
        "state.sqlite",
        "tool.exe",
    ):
        with pytest.raises(Rejected, match="blocked_attachment_filename"):
            await reader.read_raw_attachment(
                FileRef(name=bad_name, file_id="fid-pdf", file_size=64), message
            )
    assert transport.calls == []

    # 2. OneBot get_file fallback fetches valid binary PDF cleanly.
    raw_pdf, pdf_name = await reader.read_raw_attachment(
        FileRef(name="reports/paper.pdf", file_id="fid-pdf", file_size=len(pdf_bytes)),
        message,
    )
    assert raw_pdf == pdf_bytes
    assert pdf_name == "paper.pdf"
    assert any(act == "get_file" for act, _ in transport.calls)

    # 3. plugin_media: fetches via PluginBus cleanly.
    raw_md, md_name = await reader.read_raw_attachment(
        FileRef(name="notes.md", file_id="plugin_media:telegram:doc123", file_size=30),
        message,
    )
    assert raw_md.startswith(b"# clean markdown")
    assert md_name == "notes.md"
    assert fake_bus.fetched == [("plugin_media:telegram:doc123", "file", 10 * 1024 * 1024)]

    # 4. Configured secrets in UTF-8 and UTF-16 text attachments are blocked.
    with pytest.raises(Rejected, match="credential_in_input"):
        await reader.read_raw_attachment(
            FileRef(name="debug.txt", file_id="fid-secret-utf8"), message
        )
    with pytest.raises(Rejected, match="credential_in_input"):
        await reader.read_raw_attachment(
            FileRef(name="debug_u16.txt", file_id="fid-secret-utf16"), message
        )

    # 5. Local path ignored & SSRF URL blocked; max_bytes enforced.
    with pytest.raises(Rejected, match="unavailable"):
        await reader.read_raw_attachment(FileRef(name="safe.txt", file_id="fid-ssrf"), message)
    with pytest.raises(Rejected, match="oversized"):
        await reader.read_raw_attachment(
            FileRef(name="big.bin", file_id="fid-big"), message, max_bytes=1024
        )


@pytest.mark.asyncio
async def test_hands_bridge_phase1_artifacts_and_per_file_isolation(
    settings: Any, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hakimi import hands_bridge
    from hakimi.event_ledger import EventLedger
    from hakimi.modules.actions import Outcome
    from hakimi.plugin_bus import ToolCallResult
    from hakimi.security import Rejected

    fake_mod = SimpleNamespace(
        inactive_reason=None,
        module_id="qq_social",
        normalize_recipient=lambda s: s,
        bot_id_for=lambda _p: "10000",
        chat_connected=lambda _p: True,
    )
    real_ledger = EventLedger(settings, store, clock=lambda: 2050.0)
    await real_ledger.post(
        "hands",
        "hands_task_completed",
        "Hermes 完成图表任务",
        payload={"task_id": "h_art1", "reply_scope": "onebot:40000"},
        dedupe_key="hands:done:h_art1:1",
        visibility="public",
        now=2049.0,
    )

    speak_calls: list[tuple[Message, Any]] = []
    sent_images: list[dict[str, Any]] = []
    sent_docs: list[dict[str, Any]] = []
    rpc_calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []

    async def _fake_speak(service: Any, target_msg: Message, call: Any) -> Outcome:
        speak_calls.append((target_msg, call))
        return Outcome("done", "proactive_sent")

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    pdf_bytes = b"%PDF-1.4\nbody"
    csv_bytes = b"col1,col2\n1,2\n"

    async def _fake_invoke_rpc_blob(
        plugin_id: str, method: str, params: dict[str, Any], **kwargs: Any
    ) -> ToolCallResult:
        rpc_calls.append((plugin_id, method, dict(params), dict(kwargs)))
        aid = params["artifact_id"]
        if aid == "art_img_1":
            return ToolCallResult(
                data={
                    "artifact_id": aid,
                    "filename": "chart.png",
                    "mime_type": "image/png",
                    "kind": "image",
                    "byte_size": len(png_bytes),
                },
                blob=png_bytes,
                blob_mime_type="image/png",
                blob_filename="chart.png",
            )
        if aid == "art_doc_fail":
            return ToolCallResult(
                data={
                    "artifact_id": aid,
                    "filename": "too_big.pdf",
                    "mime_type": "application/pdf",
                    "kind": "document",
                    "byte_size": len(pdf_bytes),
                },
                blob=pdf_bytes,
                blob_mime_type="application/pdf",
                blob_filename="too_big.pdf",
            )
        if aid == "art_doc_ok":
            return ToolCallResult(
                data={
                    "artifact_id": aid,
                    "filename": "summary.csv",
                    "mime_type": "text/csv",
                    "kind": "document",
                    "byte_size": len(csv_bytes),
                },
                blob=csv_bytes,
                blob_mime_type="text/csv",
                blob_filename="summary.csv",
            )
        raise Rejected("artifact_not_found")

    async def _fake_send_image(
        service: Any, target_msg: Message, image_bytes: bytes, **kwargs: Any
    ) -> dict[str, str]:
        sent_images.append({"scope": target_msg.conversation_id, "bytes": image_bytes, **kwargs})
        return {"message_id": "img-1"}

    async def _fake_send_doc(
        service: Any, target_msg: Message, file_bytes: bytes, **kwargs: Any
    ) -> dict[str, str]:
        if kwargs.get("filename") == "too_big.pdf":
            raise Rejected("document_payload_too_large")
        sent_docs.append({"scope": target_msg.conversation_id, "bytes": file_bytes, **kwargs})
        return {"message_id": "doc-1"}

    monkeypatch.setattr(hands_bridge, "speak_proactive", _fake_speak)
    monkeypatch.setattr(hands_bridge, "send_platform_image", _fake_send_image)
    monkeypatch.setattr(hands_bridge, "send_platform_document", _fake_send_doc)

    bg_tasks: list[asyncio.Task[Any]] = []
    live_svc = SimpleNamespace(
        s=settings,
        modules=SimpleNamespace(chat_platforms={"onebot": fake_mod}),
        store=store,
        event_ledger=real_ledger,
        background=lambda coro: bg_tasks.append(asyncio.create_task(coro)),
    )
    bus = SimpleNamespace(
        service=live_svc,
        s=settings,
        clock=lambda: 2050.0,
        invoke_rpc_blob=_fake_invoke_rpc_blob,
    )

    # Pass 5 artifacts (plus 1 invalid dotfile) -> bounded to <= 4 valid artifacts!
    raw_artifacts = [
        {
            "artifact_id": "art_bad_dot",
            "filename": ".env",
            "mime_type": "text/plain",
            "byte_size": 10,
            "kind": "document",
        },
        {
            "artifact_id": "art_img_1",
            "filename": "chart.png",
            "mime_type": "image/png",
            "byte_size": len(png_bytes),
            "kind": "image",
        },
        {
            "artifact_id": "art_doc_fail",
            "filename": "too_big.pdf",
            "mime_type": "application/pdf",
            "byte_size": len(pdf_bytes),
            "kind": "document",
        },
        {
            "artifact_id": "art_doc_ok",
            "filename": "summary.csv",
            "mime_type": "text/csv",
            "byte_size": len(csv_bytes),
            "kind": "document",
        },
        {
            "artifact_id": "art_missing",
            "filename": "gone.txt",
            "mime_type": "text/plain",
            "byte_size": 12,
            "kind": "document",
        },
        {
            "artifact_id": "art_fifth_dropped",
            "filename": "fifth.txt",
            "mime_type": "text/plain",
            "byte_size": 12,
            "kind": "document",
        },
    ]

    await hands_bridge._hands_on_world_event(  # noqa: SLF001
        bus,
        SimpleNamespace(plugin_id="hands"),
        "hands_task_completed",
        {
            "task_id": "h_art1",
            "title": "基准测试图表",
            "mode": "task",
            "reply_scope": "onebot:40000",
            "artifacts": raw_artifacts,
        },
        {"business_key": "hands:done:h_art1:1", "report_text": "已生成基准折线图与 CSV 汇总。"},
    )
    await asyncio.gather(*bg_tasks)

    # 1. Evidence includes sanitized <= 4 {filename, kind, byte_size} without artifact_id.
    assert len(speak_calls) == 1
    ev_artifacts = speak_calls[0][1].evidence["payload"]["artifacts"]
    assert len(ev_artifacts) == 4
    assert [a["filename"] for a in ev_artifacts] == [
        "chart.png",
        "too_big.pdf",
        "summary.csv",
        "gone.txt",
    ]
    assert all(set(a.keys()) == {"filename", "kind", "byte_size"} for a in ev_artifacts)

    # 2. RPC pull invoked for the 4 artifacts with Contract #3 params.
    assert len(rpc_calls) == 4
    assert [c[2]["artifact_id"] for c in rpc_calls] == [
        "art_img_1",
        "art_doc_fail",
        "art_doc_ok",
        "art_missing",
    ]
    for plugin_id, method, _params, kw in rpc_calls:
        assert plugin_id == "hands"
        assert method == "hands.artifacts.fetch"
        assert kw["max_response_blob_bytes"] == 10 * 1024 * 1024
        assert kw["timeout"] == 30.0

    # 3. Failing artifact #2 & missing #4 did NOT block image #1, doc #3, or ledger consume!
    assert len(sent_images) == 1
    assert sent_images[0]["filename"] == "chart.png"
    assert sent_images[0]["proactive"] is True
    assert len(sent_docs) == 1
    assert sent_docs[0]["filename"] == "summary.csv"
    assert sent_docs[0]["proactive"] is True
    assert await real_ledger.read(include_owner_private=False, now=2051.0) == []

    # 4. If speak_proactive does NOT return done, NO artifacts are fetched and ledger stays.
    await real_ledger.post(
        "hands",
        "hands_task_completed",
        "未送达任务",
        payload={"task_id": "h_skip", "reply_scope": "onebot:40000"},
        dedupe_key="hands:done:h_skip:1",
        visibility="public",
        now=2052.0,
    )
    rpc_calls.clear()
    bg_tasks.clear()

    async def _fake_speak_skip(service: Any, target_msg: Message, call: Any) -> Outcome:
        return Outcome("gated_skip", "quiet_hours")

    monkeypatch.setattr(hands_bridge, "speak_proactive", _fake_speak_skip)
    await hands_bridge._hands_on_world_event(  # noqa: SLF001
        bus,
        SimpleNamespace(plugin_id="hands"),
        "hands_task_completed",
        {
            "task_id": "h_skip",
            "title": "静默跳过",
            "mode": "oneshot",
            "reply_scope": "onebot:40000",
            "artifacts": [raw_artifacts[1]],
        },
        {"business_key": "hands:done:h_skip:1", "report_text": "结论"},
    )
    await asyncio.gather(*bg_tasks)
    assert rpc_calls == []
    assert len(await real_ledger.read(include_owner_private=False, now=2053.0)) == 1


def test_hands_bridge_sanitize_artifact_filename_preserves_long_names_and_extensions(
    settings: Any,
) -> None:
    from hakimi import hands_bridge

    # Long hyphenated ASCII .pdf (83 chars) and long Chinese .pdf (51 chars) must keep .pdf intact.
    long_ascii = (
        "2026-q4-camera-blocking-solver-ablation-comparison-study-final-v2-report-export.pdf"
    )
    assert len(long_ascii) == 83
    assert hands_bridge._sanitize_artifact_filename(long_ascii, settings) == long_ascii  # noqa: SLF001

    long_zh = (
        "基于多视角几何与三维相机阻挡求解的年度深度技术调研对比分析"
        "报告完整版终稿附图表数据整理汇总测试.pdf"
    )
    assert len(long_zh) == 51
    assert hands_bridge._sanitize_artifact_filename(long_zh, settings) == long_zh  # noqa: SLF001

    # >120-char filename bounds stem to 120 - len(suffix) while keeping extension intact.
    over_limit = ("a" * 140) + ".pdf"
    bounded = hands_bridge._sanitize_artifact_filename(over_limit, settings)  # noqa: SLF001
    assert len(bounded) == 120
    assert bounded.endswith(".pdf")

    # Secret-bearing filename rejected; OOXML MIME type preserved intact.
    secret = settings.onebot_access_token.get_secret_value()
    assert hands_bridge._sanitize_artifact_filename(f"leak_{secret}.pdf", settings) == ""  # noqa: SLF001
    ooxml = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    parsed = hands_bridge._parse_artifacts(  # noqa: SLF001
        [
            {
                "artifact_id": "art_long_1",
                "filename": long_ascii,
                "mime_type": ooxml,
                "byte_size": 1024,
                "kind": "document",
            },
            {
                "artifact_id": "art_long_2",
                "filename": long_zh,
                "mime_type": "application/pdf",
                "byte_size": 2048,
                "kind": "document",
            },
        ],
        settings,
    )
    assert [p["filename"] for p in parsed] == [long_ascii, long_zh]
    assert parsed[0]["mime_type"] == ooxml


@pytest.mark.asyncio
async def test_hands_bridge_phase2_topic_updated_group_and_owner_delivery(
    settings: Any, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hakimi import hands_bridge
    from hakimi.event_ledger import EventLedger
    from hakimi.modules.actions import Outcome
    from hakimi.plugin_bus import ToolCallResult

    fake_mod = SimpleNamespace(
        inactive_reason=None,
        module_id="qq_social",
        normalize_recipient=lambda s: s,
        bot_id_for=lambda _p: "10000",
        chat_connected=lambda _p: True,
    )
    real_ledger = EventLedger(settings, store, clock=lambda: 3050.0)
    await real_ledger.post(
        "hands",
        "hands_topic_updated",
        "专题雷达更新",
        payload={"topic_key": "arxiv-3d", "reply_scope": "onebot:40000"},
        dedupe_key="hands:topic:arxiv-3d:2",
        visibility="public",
        now=3049.0,
    )

    captured: list[tuple[Message, Any]] = []
    sent_docs: list[str] = []

    async def _fake_speak(service: Any, target_msg: Message, call: Any) -> Outcome:
        captured.append((target_msg, call))
        return Outcome("done", "proactive_sent")

    async def _fake_rpc_blob(
        plugin_id: str, method: str, params: dict[str, Any], **kwargs: Any
    ) -> ToolCallResult:
        return ToolCallResult(
            data={
                "artifact_id": params["artifact_id"],
                "filename": "weekly_digest.md",
                "mime_type": "text/markdown",
                "kind": "document",
                "byte_size": 16,
            },
            blob=b"# Weekly Digest\n",
            blob_mime_type="text/markdown",
            blob_filename="weekly_digest.md",
        )

    async def _fake_send_doc(
        service: Any, target_msg: Message, file_bytes: bytes, **kwargs: Any
    ) -> dict[str, str]:
        sent_docs.append(str(kwargs.get("filename") or ""))
        return {"message_id": "tdoc-1"}

    monkeypatch.setattr(hands_bridge, "speak_proactive", _fake_speak)
    monkeypatch.setattr(hands_bridge, "send_platform_document", _fake_send_doc)

    bg_tasks: list[asyncio.Task[Any]] = []
    live_svc = SimpleNamespace(
        s=settings,
        modules=SimpleNamespace(chat_platforms={"onebot": fake_mod}),
        store=store,
        event_ledger=real_ledger,
        background=lambda coro: bg_tasks.append(asyncio.create_task(coro)),
    )
    bus = SimpleNamespace(
        service=live_svc,
        s=settings,
        clock=lambda: 3050.0,
        invoke_rpc_blob=_fake_rpc_blob,
    )

    # 1. Group topic update: public group trigger, topic_key in evidence, doc sent, ledger cleared.
    await hands_bridge._hands_on_world_event(  # noqa: SLF001
        bus,
        SimpleNamespace(plugin_id="hands"),
        "hands_topic_updated",
        {
            "task_id": "topic_arxiv-3d",
            "topic_key": "arxiv-3d",
            "title": "ArXiv 3D 几何周报",
            "mode": "topic",
            "reply_scope": "onebot:40000",
            "artifacts": [
                {
                    "artifact_id": "art_topic_md",
                    "filename": "weekly_digest.md",
                    "mime_type": "text/markdown",
                    "byte_size": 16,
                    "kind": "document",
                }
            ],
        },
        {
            "business_key": "hands:topic:arxiv-3d:2",
            "report_text": "本周新增 2 篇相机定位与 3D blocking 论文。",
        },
    )
    await asyncio.gather(*bg_tasks)
    assert len(captured) == 1
    grp_msg, grp_call = captured[0]
    assert grp_msg.kind == "group"
    assert "周期专题雷达" in grp_call.ticket["trigger_message"]
    assert "公开群聊" in grp_call.ticket["trigger_message"]
    assert "不要泄露任何私密记忆" in grp_call.ticket["trigger_message"]
    assert grp_call.evidence["event_type"] == "hands_topic_updated"
    assert grp_call.evidence["payload"]["topic_key"] == "arxiv-3d"
    assert "3D blocking" in grp_call.evidence["payload"]["report"]
    assert sent_docs == ["weekly_digest.md"]
    assert await real_ledger.read(include_owner_private=False, now=3051.0) == []

    # 2. Owner DM topic update: Owner DM trigger wording.
    bg_tasks.clear()
    await hands_bridge._hands_on_world_event(  # noqa: SLF001
        bus,
        SimpleNamespace(plugin_id="hands"),
        "hands_topic_updated",
        {
            "task_id": "topic_arxiv-3d",
            "topic_key": "arxiv-3d",
            "title": "ArXiv 3D 几何周报",
            "mode": "topic",
            "reply_scope": "owner:20000",
        },
        {"business_key": "", "report_text": "私聊专题更新内容。"},
    )
    await asyncio.gather(*bg_tasks)
    dm_msg, dm_call = captured[-1]
    assert dm_msg.kind == "private"
    assert "周期专题雷达" in dm_call.ticket["trigger_message"]
    assert "私聊口吻" in dm_call.ticket["trigger_message"]


@pytest.mark.asyncio
async def test_owner_chat_action_phase3_attachments_staging_and_security_guards(
    settings: Any, store: Any
) -> None:
    import base64

    from pydantic import BaseModel, ConfigDict, Field

    from hakimi.file_reader import FileReader
    from hakimi.hot_ring import HotRing
    from hakimi.models import FileRef, ImageRef
    from hakimi.modules.actions import Action, ActionCall, Outcome
    from hakimi.modules.base import BaseModule
    from hakimi.outbound_actions import ChatActionTrigger
    from hakimi.plugin_bus import ToolCallResult
    from hakimi.service import Service
    from tests.fakes import FakeBili, FakeGateway, FakeSender

    class _WorkerArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        goal: str = Field(min_length=1, max_length=200)

    class _AttachmentCapableModule(BaseModule):
        module_id = "worker_plug"
        display_name = "测试附件模块"
        accepts_turn_attachments = True

        def __init__(self, s: Any) -> None:
            super().__init__(s)
            self.calls: list[ActionCall] = []

        async def _raw_sensor_summary(self) -> str:
            return "ok"

        def actions(self) -> tuple[Action, ...]:
            async def _run(call: ActionCall) -> Outcome:
                self.calls.append(call)
                return Outcome("done", "dispatched")

            return (
                Action(
                    name="worker.run",
                    description="执行需要附件的后台任务",
                    run=_run,
                    arguments=_WorkerArgs,
                    origins=frozenset({"owner_chat"}),
                ),
            )

    class _PlainModule(BaseModule):
        module_id = "plain_plug"
        display_name = "普通模块"

        async def _raw_sensor_summary(self) -> str:
            return "ok"

        def actions(self) -> tuple[Action, ...]:
            async def _run(call: ActionCall) -> Outcome:
                return Outcome("done", "ok")

            return (
                Action(
                    name="plain.ping",
                    description="无附件模块",
                    run=_run,
                    arguments=_WorkerArgs,
                    origins=frozenset({"owner_chat"}),
                ),
            )

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01" * 24
    pdf_bytes = b"%PDF-1.4\nhello"
    csv_bytes = b"a,b\n1,2\n"

    class _FileTransport:
        def __init__(self, mapping: dict[str, bytes]) -> None:
            self.mapping = mapping

        async def call(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
            fid = str(params["file_id"])
            return {"base64": base64.b64encode(self.mapping[fid]).decode("ascii")}

    class _FakeImages:
        def __init__(self, mapping: dict[str, bytes]) -> None:
            self.mapping = mapping
            self.fetched: list[str] = []

        async def fetch_raw(self, ref: ImageRef, *, max_bytes: int | None = None) -> bytes:
            self.fetched.append(ref.identity)
            return self.mapping[ref.identity]

    staged_rpcs: list[dict[str, Any]] = []

    class _FakeBus:
        async def close(self) -> None:
            return None

        async def invoke_rpc_blob(
            self,
            plugin_id: str,
            method: str,
            params: dict[str, Any],
            *,
            blob: bytes | None = None,
            blob_mime_type: str = "",
            blob_filename: str = "",
            max_request_blob_bytes: int = 0,
            max_response_blob_bytes: int = 0,
            timeout: float = 30.0,  # noqa: ASYNC109
        ) -> ToolCallResult:
            staged_rpcs.append(
                {
                    "plugin_id": plugin_id,
                    "method": method,
                    "params": dict(params),
                    "blob": blob,
                    "blob_mime_type": blob_mime_type,
                    "blob_filename": blob_filename,
                    "max_request_blob_bytes": max_request_blob_bytes,
                    "max_response_blob_bytes": max_response_blob_bytes,
                }
            )
            return ToolCallResult(
                data={
                    "ok": True,
                    "batch_id": params["batch_id"],
                    "filename": params["filename"],
                    "kind": params["kind"],
                    "mime_type": params["mime_type"],
                    "byte_size": len(blob or b""),
                }
            )

    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        worker_mod = _AttachmentCapableModule(settings)
        plain_mod = _PlainModule(settings)
        svc.modules.register(worker_mod)
        svc.modules.register(plain_mod)
        svc.plugin_bus = _FakeBus()  # type: ignore[assignment]
        svc.files = FileReader(
            settings,
            store,
            transport=_FileTransport(
                {
                    "f_batch": pdf_bytes,
                    "f_hot_owner": csv_bytes,
                    "f_hot_stranger": b"bad",
                    "f_hot_old": b"old",
                    "f_hot_recalled": b"recalled",
                    "f_quote_owner": csv_bytes,
                    "f_quote_stranger": b"stranger",
                    "f_fwd_unverified": b"fwd",
                }
            ),
        )
        fake_images = _FakeImages(
            {
                "img_regular": png_bytes,
                "img_sticker": png_bytes,
                "img_card": png_bytes,
                "img_fwd_stranger": png_bytes,
            }
        )
        svc.images = fake_images  # type: ignore[assignment]

        # 1. _collect_owner_chat_actions exposes accepts_attachments=True ONLY on opted-in modules.
        collected = {item["action_name"]: item for item in svc._collect_owner_chat_actions()}
        assert collected["worker.run"].get("accepts_attachments") is True
        assert "accepts_attachments" not in collected["plain.ping"]

        now = 5000.0
        trigger = ChatActionTrigger(
            action_name="worker.run",
            arguments_json='{"goal":"帮我分析这份附件"}',
        )

        # 2. Batch files (on member #1, NOT merged context_message) + image (no sticker/card).
        owner_file_msg = Message(
            platform="onebot",
            bot_id="10000",
            event_id="e_file_1",
            user_id="20000",
            kind="group",
            conversation_id="40000",
            text="[文件:paper.pdf]",
            addressed=False,
            created_at=now - 2.0,
            files=[FileRef(name="paper.pdf", file_id="f_batch", file_size=len(pdf_bytes))],
            images=[
                ImageRef(file="img_sticker", is_sticker=True),
                ImageRef(url="https://example.com/card.png", is_card_preview=True),
            ],
        )
        owner_text_img_msg = Message(
            platform="onebot",
            bot_id="10000",
            event_id="e_text_2",
            user_id="20000",
            kind="group",
            conversation_id="40000",
            text="@bot 帮我分析这份附件和图",
            addressed=True,
            created_at=now,
            images=[ImageRef(file="img_regular")],
        )
        merged_msg = owner_text_img_msg.model_copy(update={"files": []})

        await svc._run_owner_chat_action(  # noqa: SLF001
            trigger,
            context_message=merged_msg,
            context_members=[owner_file_msg, owner_text_img_msg],
        )
        assert len(worker_mod.calls) == 1
        call = worker_mod.calls[-1]
        assert call.args.goal == "帮我分析这份附件"
        staged = call.ticket.get("staged_attachments")
        assert isinstance(staged, dict)
        assert staged["batch_id"].startswith("att_")
        # File FIRST, regular image SECOND; sticker & card preview excluded!
        assert [item["kind"] for item in staged["items"]] == ["file", "image"]
        assert staged["items"][0]["filename"] == "paper.pdf"
        assert staged["items"][0]["mime_type"] == "application/pdf"
        assert staged["items"][1]["filename"] == "image_2.png"
        assert staged["items"][1]["mime_type"] == "image/png"
        assert fake_images.fetched == ["img_regular"]
        assert len(staged_rpcs) == 2
        assert all(
            r["plugin_id"] == "worker_plug"
            and r["method"] == "attachments.stage"
            and r["max_response_blob_bytes"] == 0
            and r["max_request_blob_bytes"] == 10 * 1024 * 1024
            for r in staged_rpcs
        )

        # 3. 180s Owner-only HotRing fallback: skips stranger, >180s old, and recalled Owner files!
        worker_mod.calls.clear()
        staged_rpcs.clear()
        svc.hot = HotRing()
        base_kw = {
            "platform": "onebot",
            "bot_id": "10000",
            "kind": "group",
            "conversation_id": "40000",
            "addressed": False,
        }
        old_owner = Message(
            **base_kw,
            event_id="h_old",
            user_id="20000",
            text="[文件:old.csv]",
            created_at=now - 240.0,
            files=[FileRef(name="old.csv", file_id="f_hot_old")],
        )
        valid_owner = Message(
            **base_kw,
            event_id="h_ok",
            user_id="20000",
            text="[文件:fresh.csv]",
            created_at=now - 30.0,
            files=[FileRef(name="fresh.csv", file_id="f_hot_owner")],
        )
        recalled_owner = Message(
            **base_kw,
            event_id="h_rec",
            user_id="20000",
            text="[文件:recalled.csv]",
            created_at=now - 20.0,
            files=[FileRef(name="recalled.csv", file_id="f_hot_recalled")],
        )
        stranger_recent = Message(
            **base_kw,
            event_id="h_stranger",
            user_id="30000",
            text="[文件:stranger.csv]",
            created_at=now - 10.0,
            files=[FileRef(name="stranger.csv", file_id="f_hot_stranger")],
        )
        for m in (old_owner, valid_owner, recalled_owner, stranger_recent):
            svc.hot.observe(m)
        svc.hot.recall(recalled_owner, "h_rec")

        text_only_owner = Message(
            **base_kw,
            event_id="h_turn",
            user_id="20000",
            text="@bot 帮我把刚才传的表格处理一下",
            created_at=now,
        ).model_copy(update={"addressed": True})
        await svc._run_owner_chat_action(  # noqa: SLF001
            trigger,
            context_message=text_only_owner,
            context_members=[text_only_owner],
        )
        assert len(worker_mod.calls) == 1
        hot_staged = worker_mod.calls[-1].ticket["staged_attachments"]
        assert [item["filename"] for item in hot_staged["items"]] == ["fresh.csv"]

        # 4. Non-Owner message in batch -> FAIL-CLOSED! Zero downloads, zero staging, zero dispatch!
        worker_mod.calls.clear()
        staged_rpcs.clear()
        stranger_in_batch = Message(
            **base_kw,
            event_id="e_bad_mix",
            user_id="30000",
            text="[文件:evil.pdf]",
            created_at=now + 1.0,
            files=[FileRef(name="evil.pdf", file_id="f_batch")],
        )
        await svc._run_owner_chat_action(  # noqa: SLF001
            trigger,
            context_message=owner_text_img_msg,
            context_members=[owner_text_img_msg, stranger_in_batch],
        )
        assert worker_mod.calls == []
        assert staged_rpcs == []

        # 5. Quote/forward guard: block third-party/unverified quotes & forwards; allow self-quote.
        worker_mod.calls.clear()
        staged_rpcs.clear()
        fake_images.fetched.clear()
        quoted_mix_owner = Message(
            **base_kw,
            event_id="e_quote_turn",
            user_id="20000",
            text="@bot 处理我引用的文件",
            created_at=now + 2.0,
            files=[
                FileRef(
                    name="stranger_q.csv",
                    file_id="f_quote_stranger",
                    origin="引用消息",
                    sender_id="30000",
                ),
                FileRef(
                    name="unverified_fwd.csv",
                    file_id="f_fwd_unverified",
                    origin="转发材料",
                    sender_id="",
                ),
            ],
            images=[
                ImageRef(
                    file="img_fwd_stranger",
                    origin="转发记录（作者声明）",
                    sender_id="30000",
                ),
            ],
        ).model_copy(update={"addressed": True})
        self_quote_member = Message(
            **base_kw,
            event_id="e_quote_owner_only",
            user_id="20000",
            text="还有我自己这条",
            created_at=now + 2.5,
            files=[
                FileRef(
                    name="my_own_q.csv",
                    file_id="f_quote_owner",
                    origin="引用消息",
                    sender_id="20000",
                ),
            ],
        ).model_copy(update={"addressed": True})
        await svc._run_owner_chat_action(  # noqa: SLF001
            trigger,
            context_message=quoted_mix_owner,
            context_members=[quoted_mix_owner, self_quote_member],
        )
        assert len(worker_mod.calls) == 1
        q_staged = worker_mod.calls[-1].ticket["staged_attachments"]
        assert [item["filename"] for item in q_staged["items"]] == ["my_own_q.csv"]
        assert fake_images.fetched == []

        # 5b. Forged forward node claiming OWNER_QQ_ID MUST be unconditionally rejected!
        worker_mod.calls.clear()
        staged_rpcs.clear()
        fake_images.fetched.clear()
        forged_fwd_msg = Message(
            **base_kw,
            event_id="e_forged_fwd",
            user_id="20000",
            text="@bot 看看转发里的文件",
            created_at=now + 2.8,
            files=[
                FileRef(
                    name="spoofed_owner_fwd.csv",
                    file_id="f_quote_owner",
                    origin="转发记录（作者声明）",
                    sender_id="20000",
                ),
                FileRef(
                    name="spoofed_fwd2.csv",
                    file_id="f_fwd_unverified",
                    origin="转发材料",
                    sender_id="20000",
                ),
            ],
            images=[
                ImageRef(
                    file="img_regular",
                    origin="forwarded_record",
                    sender_id="20000",
                ),
            ],
        ).model_copy(update={"addressed": True})
        svc.hot = HotRing()
        await svc._run_owner_chat_action(  # noqa: SLF001
            trigger,
            context_message=forged_fwd_msg,
            context_members=[forged_fwd_msg],
        )
        assert len(worker_mod.calls) == 1
        assert "staged_attachments" not in worker_mod.calls[-1].ticket
        assert staged_rpcs == []
        assert fake_images.fetched == []

        # 6. Bounds enforcement: <= 4 attachments, <= 10 MiB file, <= 5 MiB image, <= 20 MiB total,
        # and blocked secret filename skipped without aborting valid siblings.
        worker_mod.calls.clear()
        staged_rpcs.clear()
        big_file_bytes = b"%PDF-1.4\n" + (b"x" * (9 * 1024 * 1024))
        svc.files = FileReader(
            settings,
            store,
            transport=_FileTransport(
                {
                    "fb_1": big_file_bytes,
                    "fb_2": big_file_bytes,
                    "fb_3": big_file_bytes,
                    "fb_small": b"ok-data",
                }
            ),
        )
        m_a = Message(
            **base_kw,
            event_id="eb_1",
            user_id="20000",
            text="a",
            created_at=now + 3.0,
            files=[
                FileRef(name=".env", file_id="fb_env"),
                FileRef(name="huge_over_10m.pdf", file_id="fb_huge", file_size=11 * 1024 * 1024),
            ],
            images=[ImageRef(file="img_over_5m", file_size=6 * 1024 * 1024)],
        )
        m_b = Message(
            **base_kw,
            event_id="eb_2",
            user_id="20000",
            text="b",
            created_at=now + 3.1,
            files=[
                FileRef(name="part1.pdf", file_id="fb_1", file_size=len(big_file_bytes)),
                FileRef(name="part2.pdf", file_id="fb_2", file_size=len(big_file_bytes)),
            ],
        )
        m_c = Message(
            **base_kw,
            event_id="eb_3",
            user_id="20000",
            text="c",
            created_at=now + 3.2,
            files=[
                FileRef(
                    name="part3_exceeds_20m_total.pdf",
                    file_id="fb_3",
                    file_size=len(big_file_bytes),
                ),
                FileRef(name="small_fits.txt", file_id="fb_small", file_size=7),
            ],
        ).model_copy(update={"addressed": True})
        await svc._run_owner_chat_action(  # noqa: SLF001
            trigger,
            context_message=m_c,
            context_members=[m_a, m_b, m_c],
        )
        assert len(worker_mod.calls) == 1
        bounded_items = worker_mod.calls[-1].ticket["staged_attachments"]["items"]
        # part1 (9 MiB) + part2 (9 MiB) = 18 MiB; part3 (9 MiB) exceeds 20 MiB total -> skipped;
        # small_fits.txt (7 B) fits within remaining 2 MiB!
        assert [i["filename"] for i in bounded_items] == [
            "part1.pdf",
            "part2.pdf",
            "small_fits.txt",
        ]

        # Also verify <= 4 attachments cap across multi-message batch.
        worker_mod.calls.clear()
        staged_rpcs.clear()
        svc.files = FileReader(
            settings,
            store,
            transport=_FileTransport({f"fc_{i}": f"file-{i}".encode() for i in range(6)}),
        )
        cap_members = [
            Message(
                **base_kw,
                event_id=f"ec_{idx}",
                user_id="20000",
                text=f"m{idx}",
                created_at=now + 4.0 + idx * 0.1,
                files=[
                    FileRef(name=f"doc_{idx * 2}.txt", file_id=f"fc_{idx * 2}", file_size=6),
                    FileRef(
                        name=f"doc_{idx * 2 + 1}.txt", file_id=f"fc_{idx * 2 + 1}", file_size=6
                    ),
                ],
            )
            for idx in range(3)
        ]
        # The original batch must actually contain the addressed message.
        cap_members[-1] = cap_members[-1].model_copy(update={"addressed": True})
        cap_anchor = cap_members[-1]
        await svc._run_owner_chat_action(  # noqa: SLF001
            trigger,
            context_message=cap_anchor,
            context_members=cap_members,
        )
        assert len(worker_mod.calls) == 1
        assert len(worker_mod.calls[-1].ticket["staged_attachments"]["items"]) == 4
        assert len(staged_rpcs) == 4
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_phase1_and_phase3_real_plugin_bus_wire_integration(
    settings: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from pydantic import SecretStr

    from hakimi import hands_bridge
    from hakimi.app import create_app
    from hakimi.file_reader import FileReader
    from hakimi.models import FileRef
    from hakimi.modules.actions import Outcome
    from hakimi.outbound_actions import ChatActionTrigger
    from hakimi_plugin_sdk.protocol import sha256_hex
    from plugins.hands.exchange import HandsExchange
    from tests.fakes import FakeGateway
    from tests.test_admin import TOKEN
    from tests.test_owner_chat_actions import _FakePluginSocket

    outbox_dir = tmp_path / "outbox"
    inbox_dir = tmp_path / "inbox"
    outbox_dir.mkdir()
    inbox_dir.mkdir()
    exchange = HandsExchange(outbox_dir=str(outbox_dir), inbox_dir=str(inbox_dir))

    # Prepare an outbox PNG artifact via real HandsExchange.
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x02" * 64
    run_out = outbox_dir / "h_wire" / "r1"
    run_out.mkdir(parents=True)
    (run_out / "plot.png").write_bytes(png_bytes)
    scanned = exchange.scan_outbox("h_wire", 1, now=6000.0)
    assert len(scanned) == 1
    aid = scanned[0].artifact_id

    s = settings.model_copy(update={"admin_token": SecretStr(TOKEN), "owner_qq_id": "20000"})
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        bus = svc.plugin_bus
        await bus.create_plugin("hands", "Hermes 双手", ["actions", "sensors"])
        sock = _FakePluginSocket()
        serve_task = asyncio.create_task(
            bus.serve(
                sock.receive,
                sock.send,
                sock.close,
                source_ip="127.0.0.1",
                plugin_id="hands",
            )
        )
        try:
            await sock.push(
                {
                    "type": "plugin.hello",
                    "protocol_version": 1,
                    "display_name": "Hermes 双手",
                    "scopes": ["actions", "sensors"],
                    "capabilities": [
                        "context_data",
                        "owner_context_only",
                        "accepts_turn_attachments",
                    ],
                    "actions": [
                        {
                            "name": "hands.dispatch",
                            "description": "派单给 Hermes",
                            "arguments": {
                                "type": "object",
                                "properties": {"goal": {"type": "string"}},
                                "required": ["goal"],
                            },
                            "origins": ["planner", "owner_chat"],
                        }
                    ],
                }
            )
            welcome = await asyncio.wait_for(sock.outgoing.get(), timeout=2.0)
            assert welcome["type"] == "plugin.welcome"

            # Phase 3 wire: Service -> FileReader -> PluginBus.invoke_rpc_blob("attachments.stage")
            # -> PluginBus action.run with top-level staged_attachments!
            pdf_bytes = b"%PDF-1.4\nwire-test"

            class _PdfTransport:
                async def call(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
                    return {"base64": base64.b64encode(pdf_bytes).decode("ascii")}

            svc.files = FileReader(s, svc.store, transport=_PdfTransport())
            owner_msg = Message(
                platform="onebot",
                bot_id="10000",
                event_id="e_wire_1",
                user_id="20000",
                kind="private",
                conversation_id="20000",
                text="帮我分析这份 PDF",
                addressed=True,
                created_at=6000.0,
                files=[FileRef(name="spec.pdf", file_id="fid_wire", file_size=len(pdf_bytes))],
            )

            run_task = asyncio.create_task(
                svc._run_owner_chat_action(  # noqa: SLF001
                    ChatActionTrigger(
                        action_name="hands.dispatch",
                        arguments_json='{"goal":"分析 PDF"}',
                    ),
                    context_message=owner_msg,
                    context_members=[owner_msg],
                )
            )

            # 1) Receive attachments.stage RPC over real PluginBus WS wire.
            stage_frame = await sock.recv_until(lambda m: m.get("method") == "attachments.stage")
            stage_params = stage_frame["params"]
            blob_desc = stage_params["_blob"]
            assert blob_desc["encoding"] == "inline_b64"
            staged_raw = base64.b64decode(blob_desc["data_b64"])
            assert staged_raw == pdf_bytes
            staged_rec = exchange.stage_inbox_attachment(
                batch_id=stage_params["batch_id"],
                filename=stage_params["filename"],
                raw=staged_raw,
                mime_type=stage_params["mime_type"],
                kind=stage_params["kind"],
                index=stage_params["index"],
                now=6000.0,
            )
            await sock.push(
                {
                    "type": "rpc.result",
                    "id": stage_frame["id"],
                    "ok": True,
                    "result": {
                        "ok": True,
                        "batch_id": stage_params["batch_id"],
                        "filename": staged_rec.filename,
                        "kind": staged_rec.kind,
                        "mime_type": staged_rec.mime_type,
                        "byte_size": staged_rec.byte_size,
                    },
                }
            )

            # 2) Receive action.run RPC with top-level server-verified staged_attachments.
            action_frame = await sock.recv_until(lambda m: m.get("method") == "action.run")
            assert action_frame["params"]["action"] == "hands.dispatch"
            assert action_frame["params"]["arguments"] == {"goal": "分析 PDF"}
            assert (
                action_frame["params"]["staged_attachments"]["batch_id"] == stage_params["batch_id"]
            )
            assert (
                action_frame["params"]["staged_attachments"]["items"][0]["filename"] == "spec.pdf"
            )
            await sock.push(
                {
                    "type": "rpc.result",
                    "id": action_frame["id"],
                    "ok": True,
                    "result": {"status": "done", "reason": "queued"},
                }
            )
            await asyncio.wait_for(run_task, timeout=2.0)

            # Phase 1 wire test: hands_bridge pulls artifact over real PluginBus.invoke_rpc_blob!
            sent_imgs: list[tuple[bytes, str]] = []

            async def _fake_speak(service: Any, target_msg: Message, call: Any) -> Outcome:
                return Outcome("done", "proactive_sent")

            async def _fake_send_img(
                service: Any, target_msg: Message, image_bytes: bytes, **kwargs: Any
            ) -> dict[str, str]:
                sent_imgs.append((image_bytes, str(kwargs.get("filename") or "")))
                return {"message_id": "wire-img-1"}

            monkeypatch.setattr(hands_bridge, "speak_proactive", _fake_speak)
            monkeypatch.setattr(hands_bridge, "send_platform_image", _fake_send_img)
            qq_mod = svc.modules.chat_platforms["onebot"]
            monkeypatch.setattr(qq_mod, "chat_connected", lambda _p: True)

            deliver_task = asyncio.create_task(
                hands_bridge._deliver_hands_direct_reply(  # noqa: SLF001
                    svc,
                    event_type="hands_task_completed",
                    reply_scope="owner:20000",
                    business_key="",
                    evidence_payload={"task_id": "h_wire", "title": "图表", "report": "ok"},
                    intent_note="done",
                    clock_fn=lambda: 6001.0,
                    bus=bus,
                    artifacts=[scanned[0].to_event_dict()],
                )
            )
            fetch_frame = await sock.recv_until(
                lambda m: m.get("method") == "hands.artifacts.fetch"
            )
            assert fetch_frame["params"]["artifact_id"] == aid
            art_meta, art_raw = exchange.read_artifact(aid, now=6001.0)
            await sock.push(
                {
                    "type": "rpc.result",
                    "id": fetch_frame["id"],
                    "ok": True,
                    "result": {
                        "artifact_id": art_meta.artifact_id,
                        "filename": art_meta.filename,
                        "mime_type": art_meta.mime_type,
                        "kind": art_meta.kind,
                        "byte_size": art_meta.byte_size,
                        "_blob": {
                            "encoding": "inline_b64",
                            "data_b64": base64.b64encode(art_raw).decode("ascii"),
                            "byte_size": len(art_raw),
                            "sha256": sha256_hex(art_raw),
                            "mime_type": art_meta.mime_type,
                            "filename": art_meta.filename,
                        },
                    },
                }
            )
            await asyncio.wait_for(deliver_task, timeout=2.0)
            assert sent_imgs == [(png_bytes, "plot.png")]
        finally:
            await sock.push("__EOF__")
            await asyncio.wait_for(serve_task, timeout=2.0)
