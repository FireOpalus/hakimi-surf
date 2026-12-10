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
        store=SimpleNamespace(session_scope=lambda m: f"{m.platform}:{m.conversation_id}"),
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
        store=SimpleNamespace(session_scope=lambda m: f"{m.platform}:{m.conversation_id}"),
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
        cap_anchor = cap_members[-1].model_copy(update={"addressed": True})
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
