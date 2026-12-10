"""Unit and integration tests for the Hermes `hands` remote plugin and session manager."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from hakimi.models import Message
from hakimi.plugin_bus.protocol import _SCOPED_ACTION_PREFIX_OWNERS, _build_action_args_model
from hakimi.plugin_bus.proxy import RemoteModuleProxy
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
    fake_bus = AsyncMock()
    fake_bus.rpc_timeout = 10.0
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

    # Planner (message=None) allowed.
    planner_ctx = await proxy.context_data(limit=4, now=1000.0, message=None)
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
        store=SimpleNamespace(session_scope=lambda m: f"{m.platform}:{m.conversation_id}"),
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
