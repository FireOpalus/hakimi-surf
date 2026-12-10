"""Tests for Slice D: `/admin/api/hands/*` backend routes and `/admin` Hermes Hands UI tab."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from admin.build import _IdCollector, audit_html, build_html
from admin.csp import content_security_policy
from hakimi.app import create_app
from hakimi.security import Rejected
from tests.fakes import FakeGateway
from tests.js_runtime import find_js_engine, load_admin_dom_harness, run_js_harness
from tests.test_admin import TOKEN

REPO_ROOT = Path(__file__).resolve().parents[1]
ADMIN_DIR = REPO_ROOT / "admin"


class _FakeHandsProxy:
    """Minimal stand-in for `RemoteModuleProxy` registered under `module_id='hands'`."""

    module_id = "hands"
    display_name = "Hermes 世界双手"
    description = "隔离的 Hermes Agent 后台执行器"
    node_region = "KR"
    admin_panel = None
    chat_platforms: tuple[str, ...] = ()
    proactive_paused = False
    inactive_reason: str | None = None

    def __init__(self) -> None:
        self.enabled = True
        self.configuration_issue: str | None = None
        self.calls: list[tuple[str, dict[str, Any], float]] = []
        self.responses: dict[str, Any] = {}
        self.errors: dict[str, Rejected] = {}

    def proactive_groups(self) -> tuple[str, ...]:
        return ()

    async def call_custom_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        payload = dict(params or {})
        self.calls.append((method, payload, timeout))
        if method in self.errors:
            raise self.errors[method]
        resp = self.responses.get(method)
        if callable(resp):
            return resp(payload)
        return dict(resp or {})


def _sample_status_rpc() -> dict[str, Any]:
    return {
        "hermes_online": True,
        "configuration_issue": None,
        "inflight_runs": 1,
        "max_concurrent_tasks": 2,
        "max_active_tasks": 5,
        "provider": "google-ai-ultra",
        "model_tiers": {
            "fast": "gemini-3.5-flash-lite",
            "standard": "gemini-4-hydrogen",
            "deep": "gemini-4-neon",
            "max": "gemini-4-carbon",
        },
        "outbox_enabled": True,
        "inbox_enabled": True,
        "active_tasks": [
            {
                "task_id": "h_abc123",
                "title": "论文对比调研",
                "model_tier": "deep",
                "model": "gemini-4-neon",
                "turns": 2,
                "status": "idle",
                "expires_at": 1763900000.0,
                "last_summary": "已完成初轮检索与表格整理",
                "last_error": "",
                "handoff_count": 0,
                "reply_scope": "owner:20000",
            }
        ],
        "radar_topics": [
            {
                "topic_key": "arxiv-daily",
                "title": "ArXiv AI 日报",
                "goal": "追踪最新多模态与 Agent 论文进展",
                "schedule_kind": "daily",
                "interval_minutes": None,
                "run_time": "09:00",
                "weekday": None,
                "model_tier": "standard",
                "reply_scope": "owner:20000",
                "enabled": True,
                "next_run_at": 1763946000.0,
                "last_run_at": 1763859600.0,
                "last_notified_at": 1763859600.0,
                "last_status": "updated",
                "last_summary": "发现 2 篇高相关论文",
                "last_error": "",
                "run_count": 4,
                "update_count": 2,
                "consecutive_failures": 0,
                "running": False,
            }
        ],
        "recent_completed": [
            {
                "task_id": "h_done01",
                "title": "框架评测报告",
                "mode": "oneshot",
                "ok": True,
                "finished_at": 1763850000.0,
                "summary": "已生成对比图表与 PDF",
                "error": "",
                "model": "gemini-4-hydrogen",
                "artifact_count": 2,
            }
        ],
    }


@pytest.fixture
async def hands_admin_api(settings):
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(TOKEN),
            "onebot_enabled": True,
            "onebot_self_id": "10000",
            "owner_qq_id": "20000",
            "onebot_allowed_groups": {"40000", "40001"},
            "group_policies": {
                "onebot:40000": "at_only",
                "onebot:40001": "muted",
            },
        }
    )
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
    async with app.router.lifespan_context(app):
        proxy = _FakeHandsProxy()
        proxy.responses["hands.tasks.list"] = _sample_status_rpc()
        proxy.responses["hands.tasks.close"] = lambda p: {
            "status": "done",
            "reason": "closed",
            "details": {"task_id": p["task_id"], "deleted": p["delete_session"]},
        }
        proxy.responses["hands.topics.upsert"] = lambda p: {
            "ok": True,
            "topic": {**p, "last_status": "never", "run_count": 0, "update_count": 0},
        }
        proxy.responses["hands.topics.toggle"] = lambda p: {
            "ok": True,
            "topic": {"topic_key": p["topic_key"], "enabled": p["enabled"]},
        }
        proxy.responses["hands.topics.run_now"] = lambda p: {
            "ok": True,
            "topic": {"topic_key": p["topic_key"], "running": True},
            "queued": True,
            "reason": "queued",
        }
        proxy.responses["hands.topics.delete"] = lambda p: {
            "ok": True,
            "deleted": True,
            "topic_key": p["topic_key"],
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers={"Authorization": "Bearer " + TOKEN},
        ) as client:
            yield app, client, proxy


def _attach_hands(app: Any, proxy: _FakeHandsProxy) -> None:
    app.state.service.modules._modules["hands"] = proxy


def _detach_hands(app: Any) -> None:
    app.state.service.modules._modules.pop("hands", None)


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("GET", "/admin/api/hands/status", None),
        ("POST", "/admin/api/hands/tasks/h_abc123/close", {"delete_session": False}),
        (
            "POST",
            "/admin/api/hands/topics",
            {
                "topic_key": "arxiv-daily",
                "goal": "追踪每日论文",
                "schedule_kind": "daily",
                "run_time": "09:00",
            },
        ),
        ("POST", "/admin/api/hands/topics/arxiv-daily/toggle", {"enabled": False}),
        ("POST", "/admin/api/hands/topics/arxiv-daily/run", {"force": True}),
        ("DELETE", "/admin/api/hands/topics/arxiv-daily", None),
    ],
)
async def test_hands_admin_requires_auth(hands_admin_api, method, path, payload) -> None:
    app, client, proxy = hands_admin_api
    _attach_hands(app, proxy)

    r_bad = await client.request(
        method, path, headers={"Authorization": "Bearer wrong-token"}, json=payload
    )
    assert r_bad.status_code == 401
    assert not proxy.calls


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("GET", "/admin/api/hands/status", None),
        ("POST", "/admin/api/hands/tasks/h_abc123/close", {"delete_session": False}),
        (
            "POST",
            "/admin/api/hands/topics",
            {
                "topic_key": "arxiv-daily",
                "goal": "追踪每日论文",
                "schedule_kind": "daily",
                "run_time": "09:00",
            },
        ),
        ("POST", "/admin/api/hands/topics/arxiv-daily/toggle", {"enabled": False}),
        ("POST", "/admin/api/hands/topics/arxiv-daily/run", {"force": True}),
        ("DELETE", "/admin/api/hands/topics/arxiv-daily", None),
    ],
)
async def test_hands_admin_disabled_when_unconfigured(settings, method, path, payload) -> None:
    app_disabled = create_app(
        settings.model_copy(update={"admin_token": SecretStr("")}),
        gateway_factory=FakeGateway,
        start_workers=False,
    )
    async with app_disabled.router.lifespan_context(app_disabled):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_disabled),
            base_url="http://127.0.0.1:12141",
        ) as unauth_client:
            r_dis = await unauth_client.request(method, path, json=payload)
            assert r_dis.status_code == 403
            assert r_dis.json()["detail"] == "admin_disabled"


async def test_hands_status_online_and_offline_graceful(hands_admin_api) -> None:
    app, client, proxy = hands_admin_api

    # 1. Plugin not registered -> 200 OK with online=False
    _detach_hands(app)
    r_unreg = await client.get("/admin/api/hands/status")
    assert r_unreg.status_code == 200
    body_unreg = r_unreg.json()
    assert body_unreg["online"] is False
    assert body_unreg["plugin_registered"] is False
    assert body_unreg["active_tasks"] == []
    assert body_unreg["radar_topics"] == []
    assert body_unreg["recent_completed"] == []
    assert body_unreg["default_reply_scope"] == "owner:20000"
    choice_scopes = [c["scope"] for c in body_unreg["reply_scope_choices"]]
    assert "owner:20000" in choice_scopes
    assert "onebot:40000" in choice_scopes
    assert "onebot:40001" not in choice_scopes  # muted group excluded

    # 2. Plugin registered but disconnected during RPC -> still 200 OK with online=False
    _attach_hands(app, proxy)
    proxy.errors["hands.tasks.list"] = Rejected("plugin_disconnected")
    r_disc = await client.get("/admin/api/hands/status")
    assert r_disc.status_code == 200
    body_disc = r_disc.json()
    assert body_disc["online"] is False
    assert body_disc["plugin_registered"] is True
    assert body_disc["offline_reason"] == "plugin_disconnected"

    # 3. Plugin online -> returns full snapshot
    proxy.errors.pop("hands.tasks.list")
    r_ok = await client.get("/admin/api/hands/status")
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["online"] is True
    assert body_ok["hermes_online"] is True
    assert body_ok["outbox_enabled"] is True
    assert body_ok["inbox_enabled"] is True
    assert body_ok["inflight_runs"] == 1
    assert body_ok["max_concurrent_tasks"] == 2
    assert body_ok["max_active_tasks"] == 5
    assert body_ok["provider"] == "google-ai-ultra"
    assert len(body_ok["active_tasks"]) == 1
    assert len(body_ok["radar_topics"]) == 1
    assert len(body_ok["recent_completed"]) == 1


async def test_hands_mutating_routes_return_503_when_offline(hands_admin_api) -> None:
    app, client, proxy = hands_admin_api
    _detach_hands(app)

    assert (
        await client.post("/admin/api/hands/tasks/h_abc123/close", json={"delete_session": False})
    ).status_code == 503
    assert (
        await client.post(
            "/admin/api/hands/topics",
            json={
                "topic_key": "arxiv-daily",
                "goal": "追踪每日论文",
                "schedule_kind": "daily",
                "run_time": "09:00",
            },
        )
    ).status_code == 503
    assert (
        await client.post("/admin/api/hands/topics/arxiv-daily/toggle", json={"enabled": False})
    ).status_code == 503
    assert (
        await client.post("/admin/api/hands/topics/arxiv-daily/run", json={"force": True})
    ).status_code == 503
    assert (await client.delete("/admin/api/hands/topics/arxiv-daily")).status_code == 503

    # Registered but disconnected -> also 503
    _attach_hands(app, proxy)
    proxy.errors["hands.topics.delete"] = Rejected("plugin_disconnected")
    r_disc = await client.delete("/admin/api/hands/topics/arxiv-daily")
    assert r_disc.status_code == 503
    assert r_disc.json()["detail"] == "plugin_disconnected"


async def test_hands_task_close_validation_and_rpc(hands_admin_api) -> None:
    app, client, proxy = hands_admin_api
    _attach_hands(app, proxy)

    r_archive = await client.post(
        "/admin/api/hands/tasks/h_abc123/close", json={"delete_session": False}
    )
    assert r_archive.status_code == 200
    assert proxy.calls[-1][0] == "hands.tasks.close"
    assert proxy.calls[-1][1] == {"task_id": "h_abc123", "delete_session": False}

    r_del = await client.post(
        "/admin/api/hands/tasks/h_abc123/close", json={"delete_session": True}
    )
    assert r_del.status_code == 200
    assert proxy.calls[-1][1] == {"task_id": "h_abc123", "delete_session": True}

    # Invalid task_id format
    r_bad_id = await client.post("/admin/api/hands/tasks/x/close", json={"delete_session": False})
    assert r_bad_id.status_code == 400
    assert r_bad_id.headers.get("X-Invalid-Field") == "task_id"

    # Extra field forbidden
    r_extra = await client.post(
        "/admin/api/hands/tasks/h_abc123/close",
        json={"delete_session": False, "evil": 1},
    )
    assert r_extra.status_code == 400
    assert r_extra.headers.get("X-Invalid-Field") == "unknown_field"

    # Strict bool type check
    r_str_bool = await client.post(
        "/admin/api/hands/tasks/h_abc123/close",
        json={"delete_session": "true"},
    )
    assert r_str_bool.status_code == 400

    # task_not_found mapped to 404
    proxy.responses["hands.tasks.close"] = {
        "status": "gated_skip",
        "reason": "task_not_found",
    }
    r_nf = await client.post(
        "/admin/api/hands/tasks/h_missing/close", json={"delete_session": False}
    )
    assert r_nf.status_code == 404
    assert r_nf.json()["detail"] == "task_not_found"


async def test_hands_topic_upsert_schedules_validation_and_reply_scope_auth(
    hands_admin_api,
) -> None:
    app, client, proxy = hands_admin_api
    _attach_hands(app, proxy)

    # 1. Blank reply_scope defaults to primary Owner DM (owner:20000) & normalizes topic_key
    r_daily = await client.post(
        "/admin/api/hands/topics",
        json={
            "topic_key": "ArXiv-Daily",
            "title": "ArXiv 日报",
            "goal": "追踪每日重要 AI 论文发布",
            "schedule_kind": "daily",
            "run_time": "09:30",
            "model_tier": "deep",
            "reply_scope": "",
            "enabled": True,
            "run_immediately": True,
        },
    )
    assert r_daily.status_code == 200
    method, params, _ = proxy.calls[-1]
    assert method == "hands.topics.upsert"
    assert params == {
        "topic_key": "arxiv-daily",
        "title": "ArXiv 日报",
        "goal": "追踪每日重要 AI 论文发布",
        "schedule_kind": "daily",
        "run_time": "09:30",
        "model_tier": "deep",
        "reply_scope": "owner:20000",
        "enabled": True,
        "run_immediately": True,
    }

    # 2. Interval schedule + authorized allowlisted group reply_scope
    r_interval = await client.post(
        "/admin/api/hands/topics",
        json={
            "topic_key": "hn_watch",
            "goal": "每 3 小时扫描开源热门项目",
            "schedule_kind": "interval",
            "interval_minutes": 180,
            "reply_scope": "onebot:40000",
        },
    )
    assert r_interval.status_code == 200
    assert proxy.calls[-1][1]["schedule_kind"] == "interval"
    assert proxy.calls[-1][1]["interval_minutes"] == 180
    assert "run_time" not in proxy.calls[-1][1]
    assert "weekday" not in proxy.calls[-1][1]
    assert proxy.calls[-1][1]["reply_scope"] == "onebot:40000"

    # 3. Weekly schedule + "owner" alias canonicalized to primary Owner DM
    r_weekly = await client.post(
        "/admin/api/hands/topics",
        json={
            "topic_key": "weekly-digest",
            "goal": "每周一汇总上周重要工程更新",
            "schedule_kind": "weekly",
            "weekday": 0,
            "run_time": "08:15",
            "reply_scope": "owner",
        },
    )
    assert r_weekly.status_code == 200
    assert proxy.calls[-1][1]["weekday"] == 0
    assert proxy.calls[-1][1]["run_time"] == "08:15"
    assert proxy.calls[-1][1]["reply_scope"] == "owner:20000"

    # 4. Unauthorized / muted / forged reply_scopes MUST be rejected with 400 before RPC
    calls_before = len(proxy.calls)
    for bad_scope in (
        "onebot:99999",  # not in allowlist
        "onebot:40001",  # muted group
        "owner:99999",  # wrong owner id
        "private:30000",  # non-owner friend
        "channel:general",  # unsupported channel prefix
        "evil:scope",  # unknown platform
    ):
        r_bad = await client.post(
            "/admin/api/hands/topics",
            json={
                "topic_key": "bad-scope",
                "goal": "测试非法推送目标",
                "schedule_kind": "daily",
                "run_time": "09:00",
                "reply_scope": bad_scope,
            },
        )
        assert r_bad.status_code == 400, f"Expected 400 for reply_scope={bad_scope!r}"
        assert r_bad.json()["detail"] == "invalid_reply_scope"
        assert r_bad.headers.get("X-Invalid-Field") == "reply_scope"
    assert len(proxy.calls) == calls_before

    # 5. Strict Pydantic validation: extra="forbid", schedule invariants, bounds, topic_key
    invalid_bodies: list[dict[str, Any]] = [
        {
            "topic_key": "arxiv-daily",
            "goal": "正常目标",
            "schedule_kind": "daily",
            "run_time": "09:00",
            "unexpected": True,
        },
        {
            "topic_key": "x",  # too short
            "goal": "正常目标",
            "schedule_kind": "daily",
            "run_time": "09:00",
        },
        {
            "topic_key": "-bad-prefix",
            "goal": "正常目标",
            "schedule_kind": "daily",
            "run_time": "09:00",
        },
        {
            "topic_key": "ok-key",
            "goal": "   ",  # blank goal
            "schedule_kind": "daily",
            "run_time": "09:00",
        },
        {
            "topic_key": "ok-key",
            "goal": "正常目标",
            "schedule_kind": "daily",
            # missing run_time
        },
        {
            "topic_key": "ok-key",
            "goal": "正常目标",
            "schedule_kind": "daily",
            "run_time": "25:00",
        },
        {
            "topic_key": "ok-key",
            "goal": "正常目标",
            "schedule_kind": "interval",
            "interval_minutes": 30,  # below 60
        },
        {
            "topic_key": "ok-key",
            "goal": "正常目标",
            "schedule_kind": "interval",
            "interval_minutes": 20000,  # above 10080
        },
        {
            "topic_key": "ok-key",
            "goal": "正常目标",
            "schedule_kind": "interval",
            # missing interval_minutes
        },
        {
            "topic_key": "ok-key",
            "goal": "正常目标",
            "schedule_kind": "weekly",
            "run_time": "09:00",
            # missing weekday
        },
        {
            "topic_key": "ok-key",
            "goal": "正常目标",
            "schedule_kind": "weekly",
            "run_time": "09:00",
            "weekday": 7,
        },
    ]
    for bad_body in invalid_bodies:
        r_inv = await client.post("/admin/api/hands/topics", json=bad_body)
        assert r_inv.status_code == 400, f"Expected 400 for body={bad_body!r}"
    assert len(proxy.calls) == calls_before

    # 6. Plugin domain errors map cleanly (sensitive -> 400, limit -> 409)
    proxy.errors["hands.topics.upsert"] = Rejected("sensitive_goal_blocked")
    r_sens = await client.post(
        "/admin/api/hands/topics",
        json={
            "topic_key": "sec-test",
            "goal": "追踪公开新闻",
            "schedule_kind": "daily",
            "run_time": "09:00",
        },
    )
    assert r_sens.status_code == 400
    assert r_sens.json()["detail"] == "sensitive_goal_blocked"

    proxy.errors["hands.topics.upsert"] = Rejected("topic_limit_reached")
    r_lim = await client.post(
        "/admin/api/hands/topics",
        json={
            "topic_key": "lim-test",
            "goal": "追踪公开新闻",
            "schedule_kind": "daily",
            "run_time": "09:00",
        },
    )
    assert r_lim.status_code == 409
    assert r_lim.json()["detail"] == "topic_limit_reached"


async def test_hands_topic_toggle_run_and_delete(hands_admin_api) -> None:
    app, client, proxy = hands_admin_api
    _attach_hands(app, proxy)

    # Toggle pause / resume
    r_pause = await client.post(
        "/admin/api/hands/topics/arxiv-daily/toggle", json={"enabled": False}
    )
    assert r_pause.status_code == 200
    assert proxy.calls[-1][:2] == (
        "hands.topics.toggle",
        {"topic_key": "arxiv-daily", "enabled": False},
    )

    r_toggle_extra = await client.post(
        "/admin/api/hands/topics/arxiv-daily/toggle",
        json={"enabled": True, "extra": 1},
    )
    assert r_toggle_extra.status_code == 400

    # Run now
    r_run = await client.post("/admin/api/hands/topics/arxiv-daily/run", json={"force": True})
    assert r_run.status_code == 200
    assert r_run.json()["queued"] is True
    assert proxy.calls[-1][:2] == (
        "hands.topics.run_now",
        {"topic_key": "arxiv-daily", "force": True},
    )

    r_run_extra = await client.post(
        "/admin/api/hands/topics/arxiv-daily/run", json={"force": True, "bad": 1}
    )
    assert r_run_extra.status_code == 400

    # Delete
    r_del = await client.delete("/admin/api/hands/topics/arxiv-daily")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert proxy.calls[-1][:2] == ("hands.topics.delete", {"topic_key": "arxiv-daily"})

    # Invalid topic_key path rejected
    assert (
        await client.post("/admin/api/hands/topics/UPPER-BAD/toggle", json={"enabled": True})
    ).status_code == 400
    assert (
        await client.post("/admin/api/hands/topics/x/run", json={"force": True})
    ).status_code == 400
    assert (await client.delete("/admin/api/hands/topics/-bad")).status_code == 400

    # topic_not_found -> 404
    proxy.errors["hands.topics.delete"] = Rejected("topic_not_found")
    r_nf = await client.delete("/admin/api/hands/topics/missing-topic")
    assert r_nf.status_code == 404
    assert r_nf.json()["detail"] == "topic_not_found"


def test_hands_admin_ui_markup_audit_and_csp() -> None:
    html = build_html()
    assert audit_html(html) == []
    policy = content_security_policy(html)
    assert "script-src 'sha256-" in policy
    assert "style-src 'sha256-" in policy

    shell_html = (ADMIN_DIR / "src" / "views" / "shell.html").read_text(encoding="utf-8")
    nav_block = shell_html.split('id="platform-nav-group"', 1)[1].split('id="system-nav-label"', 1)[
        0
    ]
    assert 'data-module="hands"' in nav_block
    assert 'id="nav-hands"' in nav_block
    assert 'data-tab="hands"' in nav_block
    assert 'aria-controls="hands"' in nav_block

    panels = dict(re.findall(r'<section id="([^"]+)" class="tab"[^>]*>(.*?)</section>', html, re.S))
    assert 'id="catalog-icon-hands"' in panels["modules"]
    assert "hands" in panels
    hands_html = panels["hands"]
    for expected_id in (
        "hands-refresh",
        "hands-status-pills",
        "hands-overview",
        "hands-status-note",
        "hands-topics-count",
        "hands-topics-table",
        "hands-topic-details",
        "hands-topic-form",
        "hands-topic-key",
        "hands-topic-title",
        "hands-topic-goal",
        "hands-topic-schedule-kind",
        "hands-topic-model-tier",
        "hands-topic-interval",
        "hands-topic-run-time",
        "hands-topic-weekday",
        "hands-topic-scope",
        "hands-topic-scope-list",
        "hands-topic-enabled",
        "hands-topic-run-now",
        "hands-topic-submit",
        "hands-topic-reset",
        "hands-tasks-table",
        "hands-recent-table",
        "hands-actions",
    ):
        assert f'id="{expected_id}"' in hands_html

    shell_js = (ADMIN_DIR / "src" / "js" / "08c-shell.js").read_text(encoding="utf-8")
    assert "hands:()=>App.views.handsTab()" in shell_js

    modules_js = (ADMIN_DIR / "src" / "js" / "08a-modules.js").read_text(encoding="utf-8")
    assert "'hands-actions'" in modules_js


def test_hands_admin_ui_js_runtime() -> None:
    find_js_engine("No local JS engine available for Hands admin JS runtime test")
    html = build_html()
    assert audit_html(html) == []
    collector = _IdCollector()
    collector.feed(html)

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    hands_js = (ADMIN_DIR / "src" / "js" / "08d-hands.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'tok-hands';
    App.core.tab = 'hands';

    const apiCalls = [];
    const confirmCalls = [];
    let confirmAnswer = true;
    App.core.confirmDialog = async (msg, opts) => {{
      confirmCalls.push({{ msg, opts }});
      return confirmAnswer;
    }};

    let loadModuleCalls = 0;
    let loadModuleOffline = false;
    App.actions.loadModule = async (id) => {{
      loadModuleCalls++;
      if (loadModuleOffline) throw Error('模块当前未注册，请刷新目录。');
      return {{ id, enabled: true, actions: [] }};
    }};
    let offlineHintText = '';
    App.views.renderModuleOfflineHint = (container, msg) => {{
      offlineHintText = msg;
      container.replaceChildren(App.core.el('p', msg, 'muted'));
    }};

    let statusResponse = {{
      online: true,
      enabled: true,
      hermes_online: true,
      inflight_runs: 1,
      max_concurrent_tasks: 2,
      max_active_tasks: 5,
      provider: 'google-ai-ultra',
      model_tiers: {{ fast: 'flash-lite', standard: 'hydrogen' }},
      outbox_enabled: true,
      inbox_enabled: false,
      default_reply_scope: 'owner:20000',
      reply_scope_choices: [
        {{ scope: 'owner:20000', label: 'Owner 私聊（QQ）' }},
        {{ scope: 'onebot:40000', label: '授权群聊（onebot:40000）' }}
      ],
      radar_topics: [
        {{
          topic_key: 'arxiv-daily',
          title: 'ArXiv 日报',
          goal: '每日汇总 AI 论文',
          schedule_kind: 'daily',
          interval_minutes: 0,
          run_time: '09:00',
          weekday: null,
          model_tier: 'standard',
          reply_scope: 'owner:20000',
          enabled: true,
          next_run_at: 1763946000,
          last_run_at: 1763859600,
          last_status: 'updated',
          last_summary: '发现 2 篇新论文',
          last_error: '',
          run_count: 3,
          update_count: 2,
          consecutive_failures: 0,
          running: false
        }}
      ],
      active_tasks: [
        {{
          task_id: 'h_abc123',
          title: '调研对比',
          status: 'idle',
          model_tier: 'deep',
          model: 'gemini-4-neon',
          turns: 2,
          expires_at: 1763950000,
          reply_scope: 'onebot:40000',
          last_summary: '完成首轮检索',
          last_error: ''
        }}
      ],
      recent_completed: [
        {{
          task_id: 'h_done01',
          title: 'PDF 报告',
          mode: 'oneshot',
          ok: true,
          finished_at: 1763850000,
          model: 'gemini-4-hydrogen',
          summary: '已交付产物',
          artifact_count: 2
        }}
      ]
    }};

    App.core.api = async (path, method = 'GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'hands/status') return statusResponse;
      if (path.endsWith('/run')) return {{ ok: true, queued: true, reason: 'queued' }};
      return {{ ok: true }};
    }};

    {hands_js}

    function findButtons(root) {{
      const out = [];
      const walk = node => {{
        if (!node) return;
        if (node.tagName === 'BUTTON') out.push(node);
        for (const c of node.children || []) walk(c);
      }};
      walk(root);
      return out;
    }}

    (async () => {{
      // 1. Online render
      await App.views.handsTab();
      assert(loadModuleCalls === 1, 'handsTab must call loadModule(hands)');
      assert($('hands-status-pills').textContent.includes('插件在线'), 'online pill missing');
      assert($('hands-status-pills').textContent.includes('Hermes 在线'), 'hermes pill missing');
      assert(
        $('hands-status-pills').textContent.includes('Outbox 产物回传已开启'),
        'outbox pill missing'
      );
      assert($('hands-topics-table').textContent.includes('ArXiv 日报'), 'topic row missing');
      assert($('hands-tasks-table').textContent.includes('h_abc123'), 'active task missing');
      assert(
        $('hands-recent-table').textContent.includes('2 个产物'),
        'artifact count pill missing'
      );
      assert($('hands-topic-submit').disabled === false, 'submit enabled when online');

      // 2. Topic row actions: edit (daily w/ interval_minutes:0), toggle, run, delete
      const topicBtns = findButtons($('hands-topics-table'));
      const editBtn = topicBtns.find(b => b.textContent === '编辑');
      const toggleBtn = topicBtns.find(b => b.textContent === '暂停');
      const runBtn = topicBtns.find(b => b.textContent === '立即运行');
      const delBtn = topicBtns.find(b => b.textContent === '删除');
      assert(editBtn && toggleBtn && runBtn && delBtn, 'topic action buttons missing');

      // Regression: editing a daily topic with interval_minutes=0 must NOT leave invalid value=0
      // or enabled hidden inputs that would block browser HTML5 form submission.
      editBtn.dispatch('click');
      assert($('hands-topic-details').open === true, 'edit opens details fold');
      assert($('hands-topic-interval').value === '360', 'interval_minutes=0 falls back to 360');
      assert($('hands-topic-interval').disabled === true, 'interval disabled for daily');
      assert($('hands-topic-interval').required === false, 'interval not required for daily');
      assert($('hands-topic-run-time').disabled === false, 'run_time enabled for daily');
      assert($('hands-topic-run-time').required === true, 'run_time required for daily');
      assert($('hands-topic-weekday').disabled === true, 'weekday disabled for daily');

      $('hands-topic-schedule-kind').value = 'interval';
      $('hands-topic-schedule-kind').dispatch('change');
      assert($('hands-topic-interval').disabled === false, 'interval enabled for interval');
      assert($('hands-topic-interval').required === true, 'interval required for interval');
      assert($('hands-topic-run-time').disabled === true, 'run_time disabled for interval');
      assert($('hands-topic-weekday').disabled === true, 'weekday disabled for interval');

      toggleBtn.dispatch('click');
      await flush();
      assert(
        apiCalls.some(
          c =>
            c.path === 'hands/topics/arxiv-daily/toggle' &&
            c.method === 'POST' &&
            c.data.enabled === false
        ),
        'toggle click must POST enabled:false'
      );

      runBtn.dispatch('click');
      await flush();
      assert(
        apiCalls.some(
          c =>
            c.path === 'hands/topics/arxiv-daily/run' &&
            c.method === 'POST' &&
            c.data.force === true
        ),
        'run click must POST force:true'
      );

      confirmAnswer = true;
      delBtn.dispatch('click');
      await flush();
      assert(
        confirmCalls.some(c => c.opts?.danger === true),
        'delete must prompt danger confirmDialog'
      );
      assert(
        apiCalls.some(c => c.path === 'hands/topics/arxiv-daily' && c.method === 'DELETE'),
        'confirmed delete must call DELETE hands/topics/arxiv-daily'
      );

      // 3. Upsert form submission (weekly schedule -> typed weekday int & run_time)
      $('hands-topic-key').value = 'Weekly-AI';
      $('hands-topic-title').value = '每周 AI 速览';
      $('hands-topic-goal').value = '整理本周重要开源发布';
      $('hands-topic-schedule-kind').value = 'weekly';
      $('hands-topic-schedule-kind').dispatch('change');
      assert($('hands-schedule-interval-wrap').hidden === true, 'interval hidden for weekly');
      assert($('hands-schedule-weekday-wrap').hidden === false, 'weekday shown for weekly');
      assert($('hands-topic-interval').disabled === true, 'interval disabled for weekly');
      assert($('hands-topic-run-time').disabled === false, 'run_time enabled for weekly');
      assert($('hands-topic-weekday').disabled === false, 'weekday enabled for weekly');
      assert($('hands-topic-weekday').required === true, 'weekday required for weekly');
      $('hands-topic-weekday').value = '2';
      $('hands-topic-run-time').value = '10:30';
      $('hands-topic-model-tier').value = 'deep';
      $('hands-topic-scope').value = 'onebot:40000';
      $('hands-topic-enabled').checked = true;
      $('hands-topic-run-now').checked = true;
      $('hands-topic-form').dispatch('submit', {{ submitter: $('hands-topic-submit') }});
      await flush();
      const upsertCall = apiCalls.find(c => c.path === 'hands/topics' && c.method === 'POST');
      assert(upsertCall, 'form submit must POST hands/topics');
      assert(upsertCall.data.topic_key === 'weekly-ai', 'topic_key lowercased');
      assert(upsertCall.data.weekday === 2, 'weekday sent as int');
      assert(upsertCall.data.run_time === '10:30', 'run_time sent');
      assert(upsertCall.data.interval_minutes === undefined, 'unused interval omitted');
      assert(upsertCall.data.run_immediately === true, 'run_immediately sent');

      // 4. Task close button (archive + delete_session)
      const taskBtns = findButtons($('hands-tasks-table'));
      const archiveBtn = taskBtns.find(b => b.textContent === '归档关闭');
      assert(archiveBtn, 'archive button missing');
      archiveBtn.dispatch('click');
      await flush();
      assert(
        apiCalls.some(
          c => c.path === 'hands/tasks/h_abc123/close' && c.data.delete_session === false
        ),
        'archive click must POST close with delete_session:false'
      );

      // 5. Offline graceful rendering
      loadModuleOffline = true;
      statusResponse = {{
        online: false,
        enabled: false,
        hermes_online: false,
        offline_reason: 'hands_plugin_offline',
        active_tasks: [],
        radar_topics: [],
        recent_completed: [],
        reply_scope_choices: []
      }};
      await App.views.handsTab();
      assert($('hands-status-pills').textContent.includes('插件离线'), 'offline pill missing');
      assert($('hands-topic-submit').disabled === true, 'submit disabled when offline');
      assert(offlineHintText.includes('未在线'), 'offline module actions hint missing');

      // 6. Logout cleanup
      App.core.logout();
      assert($('hands-status-pills').children.length === 0, 'logout clears pills');
      assert($('hands-overview').children.length === 0, 'logout clears overview');
      assert($('hands-topics-table').children.length === 0, 'logout clears topics table');
      assert($('hands-tasks-table').children.length === 0, 'logout clears tasks table');
      assert($('hands-recent-table').children.length === 0, 'logout clears recent table');
      assert($('hands-status-note').textContent === '', 'logout clears note');
    }})().catch(err => {{
      console.error(err && err.stack || String(err));
      process.exit(1);
    }});
    """
    run_js_harness(harness, cwd=REPO_ROOT)
