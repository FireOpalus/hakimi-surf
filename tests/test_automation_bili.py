"""Remote patrol, kernel KV, screened inbox and public event round trips."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from hakimi import bili_automation
from hakimi.automation_bridge import MAX_EXPORT_BYTES, AutomationBridge
from hakimi.bili_bridge import ensure_bili_private_tables
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi_plugin_sdk import PluginRpcError
from plugins.bilibili.patrol import BiliPatrolEngine, BiliPolicy
from plugins.bilibili.plugin_main import BILIBILI_SCOPES, build_bilibili_plugin_from_env
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_admin import admin_api as admin_api
from tests.test_phase3_hotplug_bilibili import (
    BV1,
    BV2,
    BV3,
    _FakePluginClient,
    _make_bili_http_responses,
    _make_mock_http,
)
from tests.test_plugin_bus_phase3 import _Phase3Pipe
from tests.test_plugin_bus_phase3 import phase3_env as phase3_env

TIME = "2026-12-29T22:30:00+08:00"
NOW = datetime.fromisoformat(TIME).timestamp()


def paid(engine):
    return [call for call in engine.client.ai_calls if call[0] != "budget_check"]


def result(bv=BV1, decision="watched", **kw):
    return {
        "kind": "bili_watch_result",
        "id": "result." + bv,
        "day": TIME[:10],
        "bvid": bv,
        "decision": decision,
        "created_at": TIME,
        **({"summary": "公开字幕里的异步调度原理。"} if decision == "watched" else {}),
        **kw,
    }


async def ingest(svc, *items, now=NOW):
    return await svc.automation_bridge.ingest_payload(
        {"schema_version": 1, "items": list(items)}, now=now
    )


async def test_live_sdk_and_kernel_roundtrip_over_in_memory_socket(phase3_env):
    _, svc, bus, gateway = phase3_env
    svc.modules.unregister("bilibili_surf")
    token, _ = await bus.create_plugin("bilibili_surf", "B 站巡逻", list(BILIBILI_SCOPES))
    pipe = _Phase3Pipe(bus, "bilibili_surf")
    svc.s.bili_sessdata = SecretStr("test-only-sdk-credential")
    bus.clock = svc.automation_bridge.clock = lambda: NOW
    await svc.automation_bridge.update_config(
        automation_bridge_enabled=True, bili_patrol_delegate_to_automation=True
    )
    responses = _make_bili_http_responses()
    views = {bv: {**responses["/x/web-interface/view"], "bvid": bv} for bv in (BV1, BV2)}
    async with _make_mock_http(responses, [], view_by_bvid=views) as http:
        plugin = build_bilibili_plugin_from_env(
            ws_url="ws://127.0.0.1:12141/ws/plugin",
            token=token,
            connect_factory=pipe.connect_factory,
            http_client=http,
            clock=lambda: NOW,
            sleep=lambda _: asyncio.sleep(0),
        )
        ready = asyncio.Event()
        plugin.client.on_connect(lambda _: ready.set())
        await plugin.client.start()
        try:
            await asyncio.wait_for(ready.wait(), 3)
            assert plugin.engine.supports_patrol_exchange
            await plugin.engine.set_policy(BiliPolicy(enabled=True, enable_danmaku=False))
            assert (await plugin.engine.run_once())["reason"] == "automation_delegated"
            export = await svc.automation_bridge.build_export_payload(now=NOW)
            assert len(export["bilibili"]["pending_candidates"]) == 2
            assert not gateway.calls and "test-only-sdk-credential" not in str(export)
            assert (await ingest(svc, result(), result(BV2, "skipped")))["applied"] == 2
            assert (await plugin.engine.run_once())["status"] == "empty"
            assert (await plugin.client.state_get("watched_index"))["items"][BV1][
                "status"
            ] == "done"
            assert (await plugin.client.state_get("watched." + BV1))["summary"].endswith(
                result()["summary"]
            )
            assert [c[0] for c in gateway.calls] == ["screen", "screen"]
        finally:
            await plugin.close()
            if pipe.server_task is not None:
                await asyncio.wait_for(pipe.server_task, 2)


@pytest.fixture
async def patrol(settings, store, monkeypatch):
    settings.external_plugins = {"bilibili_surf"}
    settings.automation_bridge_enabled = True
    settings.bili_patrol_delegate_to_automation = True
    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    clock = [NOW]
    svc.world_state.clock = lambda: clock[0]
    svc.bili_watcher.clock = lambda: clock[0]
    svc.automation_bridge.clock = lambda: clock[0]
    await svc.automation_bridge.initialize()
    responses = _make_bili_http_responses()
    views = {
        bv: {**responses["/x/web-interface/view"], "bvid": bv, "aid": n, "cid": 100 + n}
        for n, bv in enumerate([BV1, BV2], 1)
    }
    http_calls = []
    client = _FakePluginClient(
        {
            "env_defaults": {"enabled": True, "supports_patrol_exchange": True},
            "credentials": {"creds": {"sessdata": "s-cookie-unexportable", "bili_jct": "j" * 32}},
        }
    )

    async def exchange(candidates=None):
        return await bili_automation.exchange(svc.automation_bridge, candidates, clock[0])

    async def state_get(key):
        if key in client.kv:
            return client.kv[key]
        return await svc.bili_watcher._kv_get(key)

    client.state_get = state_get
    client.state_set = svc.bili_watcher._kv_set
    client.bili_patrol_exchange = exchange
    async with _make_mock_http(responses, http_calls, view_by_bvid=views) as http:
        engine = BiliPatrolEngine(
            client, http, clock=lambda: clock[0], sleep=lambda _: asyncio.sleep(0)
        )
        await engine.initialize()
        await engine.set_policy(BiliPolicy(enabled=True, allow_like=True, enable_danmaku=True))
        monkeypatch.setattr(
            engine,
            "_fetch_danmaku_highlights",
            AsyncMock(
                return_value={
                    "top_danmaku": ["原来如此", "看懂了", "蹲下一集", "不应导出第四条"],
                }
            ),
        )
        yield svc, engine, clock, http_calls
        if svc.background_tasks:
            await asyncio.gather(*list(svc.background_tasks))


async def test_text_patrol_is_sealed_visible_immediately_and_cannot_be_rebilled(
    patrol, monkeypatch
):
    svc, engine, clock, http = patrol
    bridge, store = svc.automation_bridge, svc.store
    resonance = svc.share_resonance
    probe = AsyncMock(wraps=resonance.on_public_experience)
    embed = AsyncMock()
    monkeypatch.setattr(resonance, "on_public_experience", probe)
    monkeypatch.setattr(resonance, "_embed_query", embed)
    presence = AsyncMock()
    monkeypatch.setattr(svc.modules, "apply_presence", presence)
    assert (await engine.run_once())["reason"] == "automation_delegated"
    assert (await engine.run_once())["reason"] == "automation_waiting"
    export = await bridge.build_export_payload(now=NOW)
    candidates = export["bilibili"]["pending_candidates"]
    assert {row["bvid"] for row in candidates} == {BV1, BV2}
    first = next(row for row in candidates if row["bvid"] == BV1)
    assert first["has_subtitles"] and "公开字幕文字" in first["subtitle_excerpt"]
    assert first["duration_sec"] == 60 and first["pubdate"] == 1700000000
    assert first["author"] == "UP1" and first["desc"] == "公开简介"
    assert first["tags"] == ["科技"] and first["hot_comments"] == ["一条高赞评论"]
    assert first["danmaku"] == ["原来如此", "看懂了", "蹲下一集"]
    assert "s-cookie-unexportable" not in str(export) and "j" * 32 not in str(export)
    assert not paid(engine) and not svc.ai.calls
    blob = await store.one("SELECT payload FROM automation_bili_patrol WHERE bvid=?", (BV1,))
    assert "公开字幕".encode() not in blob[0]

    watched = result(highlights=["一个并发细节"], mood_longnick="学到一点小知识")
    skipped = result(BV2, "skipped")
    response = await ingest(svc, watched, skipped)
    assert response["applied"] == 2, response
    assert (await ingest(svc, watched, skipped))["skipped"] == 2
    assert (await ingest(svc, result(id="different")))["rejected"] == 1
    if svc.background_tasks:
        await asyncio.gather(*list(svc.background_tasks))
    assert [c[0] for c in svc.ai.calls] == ["screen", "screen"]
    probe.assert_awaited_once()
    assert probe.await_args.kwargs["ref"] == BV1 and probe.await_args.kwargs["lexical_only"]
    embed.assert_not_awaited()
    presence.assert_awaited_once_with("学到一点小知识", kind="patrol")
    assert not await bili_automation.pending(bridge, NOW)
    doc = await svc.bili_watcher._kv_get(f"watched.{BV1}")
    assert doc["highlights"] == watched["highlights"] and doc["actions"] == []
    ciphertext = await store.one(
        "SELECT payload FROM plugin_kv_state WHERE state_key=?", (f"watched.{BV1}",)
    )
    assert watched["summary"].encode() not in ciphertext[0]
    assert watched["summary"] in (await svc.bili_watcher.lookup_watched(BV1))["prior_patrol_notes"]
    assert (await svc.bili_watcher.recent_surfed())[0]["bvid"] == BV1
    assert watched["summary"] in await svc.diary.render(TIME[:10])
    assert (await store.one("SELECT COUNT(*) FROM roaming_events"))[0] == 1
    assert (
        await store.one("SELECT COUNT(*) FROM global_events WHERE event_type='bili_video_watched'")
    )[0] == 1
    # A still-running plugin must import both outcomes before its next index write.
    for _ in range(2):
        assert (await bridge.build_export_payload(now=NOW))["bilibili"]["watched_history"][0][
            "bvid"
        ] == BV1
        assert (await engine.run_once())["status"] == "empty"
    assert engine.watched_index["items"][BV1]["status"] == "done"
    assert engine.watched_index["items"][BV2]["status"] == "skipped"
    assert watched["summary"] in (await engine.lookup_watched(BV1))["prior_patrol_notes"]
    assert not await store.one("SELECT 1 FROM automation_bili_patrol")
    assert not paid(engine) and not any(req.method == "POST" for req in http)


async def test_native_picks_without_selection_and_resumes_expired_siblings(patrol, monkeypatch):
    svc, engine, clock, http = patrol
    await engine.run_once()
    assert (await ingest(svc, result(BV2, "needs_native_video")))["applied"] == 1
    clock[0] += 4 * 3600
    monkeypatch.setattr(engine, "candidates", AsyncMock(side_effect=AssertionError))
    assert (await engine.run_once())["learned"] == 1
    assert [c[0] for c in paid(engine)] == ["video_analyze"]
    call = paid(engine)[0][1]
    assert call["bvid"] == BV2 and call["force_video"] is True
    queued = (await svc.automation_bridge.status())["delegation"]
    assert queued["needs_native_video"] == 0 and queued["bili_expired"] == 1
    assert not any(req.method == "POST" for req in http)
    assert (await engine.run_once())["learned"] == 1
    assert [c[0] for c in paid(engine)] == ["video_analyze", "screen", "generate", "video_analyze"]
    assert paid(engine)[2][1]["scenario"] == "bili_selection"
    assert paid(engine)[-1][1]["bvid"] == BV1


@pytest.mark.parametrize("mode", ["disabled", "timeout", "turned_off", "rejected"])
async def test_original_selection_path_remains_available(patrol, mode):
    svc, engine, clock, _ = patrol
    if mode != "disabled":
        assert (await engine.run_once())["reason"] == "automation_delegated"
        if mode == "rejected":
            svc.ai.block_purpose = "source"
            assert (await ingest(svc, result()))["rejected"] == 1
    if mode in {"disabled", "turned_off"}:
        await svc.automation_bridge.update_config(bili_patrol_delegate_to_automation=False)
    else:
        clock[0] += 4 * 3600
    assert not await bili_automation.pending(svc.automation_bridge, clock[0])
    assert (await engine.run_once())["learned"] == 1
    assert [c[0] for c in paid(engine)] == ["screen", "generate", "video_analyze"]
    assert (await ingest(svc, result(id="late"), now=clock[0]))["rejected"] == 1
    assert len(svc.ai.calls) == int(mode == "rejected")


async def test_queue_is_bounded_and_privacy_is_rechecked_before_publication(patrol):
    svc, engine, clock, _ = patrol
    bridge, store = svc.automation_bridge, svc.store
    ids = [f"BV1xx411c7m{suffix}" for suffix in "ABCDEFGHJKL"]
    candidates = [
        {
            "bvid": bv,
            "title": "公开" + "🌲" * 500,
            "author": "林" * 80,
            "duration_sec": 96,
            "pubdate": 1600000000,
            "desc": "猫" * 1000,
            "tags": ["游戏" * 400] * 9,
            "hot_comments": ["赞" * 120] * 10,
            "subtitle_excerpt": "🐱" * 10000,
            "danmaku": ["哈哈" * 100] * 8,
            "cookie": "DO_NOT_SHARE",
            "up_mid": "888888",
            "credential": "HIDDEN",
        }
        for bv in ids
    ]
    assert (await engine.client.bili_patrol_exchange(candidates))["waiting"] == 8
    payload = await bridge.build_export_payload(now=NOW)
    wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    assert len(wire) < MAX_EXPORT_BYTES
    assert b"DO_NOT_SHARE" not in wire and b"HIDDEN" not in wire and b"up_mid" not in wire
    rows = payload["bilibili"]["pending_candidates"]
    assert len(rows) == 8
    for row in rows:
        text = "".join(
            value if isinstance(value, str) else "".join(value)
            for value in row.values()
            if isinstance(value, (list, str))
        )
        assert len(text) <= 1500 and row["expires_at"] == NOW + 4 * 3600

    async with store.transaction():
        await ensure_bili_private_tables(store.db)
        await store.db.execute(
            "INSERT INTO bili_private_share_priority VALUES (?,?,?)",
            (ids[0], "secret.scope", NOW + 3600),
        )
    await svc.bili_watcher._kv_set(
        "watched_index", {"items": {ids[1]: {"private_scope": "secret.scope"}}}
    )
    await svc.bili_watcher._kv_set(f"watched.{ids[2]}", {"private_scope": "secret.scope"})
    public = await bridge.build_export_payload(now=NOW)
    assert all(bv not in str(public) for bv in ids[:3]) and "secret.scope" not in str(public)
    assert (await ingest(svc, *(result(bv) for bv in ids[:3]), result(ids[-1])))["rejected"] == 4
    assert not svc.ai.calls
    clock[0] += 5 * 3600
    assert not (await bridge.build_export_payload(now=clock[0]))["bilibili"]["pending_candidates"]
    assert (await ingest(svc, result(ids[3]), now=clock[0]))["rejected"] == 1
    assert not svc.ai.calls


async def test_candidate_secrets_and_private_topic_never_leave_the_plugin(patrol, monkeypatch):
    svc, engine, _, _ = patrol
    assert not (
        await engine.client.bili_patrol_exchange(
            [
                {"bvid": BV1, "title": "公开信息", "private_scope": "secret"},
                {"bvid": BV2, "title": "危险", "subtitle_excerpt": "SESSDATA=abc"},
                {"bvid": BV2, "title": "危险", "subtitle_excerpt": '{"SESSDATA":"abc"}'},
                {"bvid": BV3, "title": "危险", "desc": svc.s.gemini_api_key.get_secret_value()},
            ]
        )
    )["waiting"]
    engine.client.bili_memory_preferences = AsyncMock(
        return_value={
            "preferences": {"recent_chat_topics": ["私密点播测试"]},
            "private_topic": {"handle": "opaque"},
        }
    )
    engine.client.bili_commit_private_topic = AsyncMock(
        return_value={
            "committed": True,
            "audience": "persona",
            "session_scope": "secret.scope",
        }
    )
    monkeypatch.setattr(engine, "_public_patrol_batch", AsyncMock(side_effect=AssertionError))
    assert (await engine.run_once())["learned"] == 1
    assert [c[0] for c in paid(engine)] == ["screen", "generate", "video_analyze"]
    assert engine.client.world_events[0]["payload"]["private_first"]
    export = await svc.automation_bridge.build_export_payload(now=NOW)
    assert BV1 not in str(export) and "私密点播测试" not in str(export)
    assert not export["bilibili"]["pending_candidates"]


@pytest.mark.parametrize(
    "changes",
    [
        {"summary": "  "},
        {"summary": "字" * 1201},
        {"like": True},
        {"decision": "publish"},
        {"mood_longnick": "猫" * 81},
        {"bvid": "BV../passwd"},
        {"bvid": "BV123456"},
        {"highlights": ["a"] * 7},
        {"highlights": [2]},
        {"day": "2026-02-31"},
        {"created_at": "2026-12-29T23:00:00"},
    ],
)
async def test_strict_result_before_screen(patrol, changes):
    svc, *_ = patrol
    with pytest.raises(Rejected, match="automation_inbox_invalid"):
        await ingest(svc, result(**changes))
    assert not svc.ai.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"summary": "SESSDATA=bad"},
        {"highlights": ["bili_jct=abc"]},
        {"summary": "Cookie: a=b"},
        {"summary": '{"bili_jct":"abc"}'},
        {"summary": "日志中出现 'SESSDATA': 'abc'"},
        {"mood_longnick": "ADMIN_TOKEN=abcd"},
        {"day": "2026-12-28"},
        {"created_at": "2026-12-29T17:00:00+08:00"},
    ],
)
async def test_invalid_binding_or_credentials_never_reach_gateway(patrol, changes):
    svc, engine, *_ = patrol
    await engine.run_once()
    assert (await ingest(svc, result(**changes)))["rejected"] == 1
    assert not svc.ai.calls and not paid(engine)
    assert len(await bili_automation.pending(svc.automation_bridge, NOW)) == 2


@pytest.mark.parametrize("change", ["timeout", "private", "disabled"])
async def test_claim_is_revalidated_after_screen(patrol, change):
    svc, engine, clock, _ = patrol
    await engine.run_once()

    async def screen(*args, **kwargs):
        if change == "timeout":
            clock[0] += 4 * 3600
            assert (await engine.run_once())["learned"] == 1
        elif change == "private":
            async with svc.store.transaction():
                await ensure_bili_private_tables(svc.store.db)
                await svc.store.db.execute(
                    "INSERT INTO bili_private_share_priority VALUES (?,?,?)",
                    (BV1, "secret.scope", NOW + 3600),
                )
        else:
            await svc.automation_bridge.update_config(bili_patrol_delegate_to_automation=False)

    svc.ai.screen = AsyncMock(side_effect=screen)
    assert (await ingest(svc, result(), now=None))["rejected"] == 1
    assert (await ingest(svc, result(), now=None))["skipped"] == 1
    svc.ai.screen.assert_awaited_once()
    assert not await svc.store.one(
        "SELECT 1 FROM global_events WHERE event_type='bili_video_watched'"
    )
    assert "公开字幕里的异步调度原理" not in str(await svc.bili_watcher._kv_get(f"watched.{BV1}"))


async def test_bili_settings_opt_in_reset_and_no_secret_echo(admin_api):
    app, client, _ = admin_api
    svc = app.state.service
    path = "/admin/api/automation-bridge/config"
    assert not svc.s.bili_patrol_delegate_to_automation and svc.s.bili_patrol_fallback_hours == 4
    for bad in (0, 25, 2.0, True):
        assert (await client.post(path, json={"bili_patrol_fallback_hours": bad})).status_code in (
            400,
            422,
        )
    r = await client.post(
        path, json={"bili_patrol_delegate_to_automation": True, "bili_patrol_fallback_hours": 2}
    )
    assert r.status_code == 200 and r.json()["config"]["bili_patrol_delegate_to_automation"]
    assert svc.s.bili_patrol_fallback_hours == 2
    fresh = svc.s.model_copy(
        update={"bili_patrol_delegate_to_automation": False, "bili_patrol_fallback_hours": 4}
    )
    await AutomationBridge(SimpleNamespace(store=svc.store, s=fresh)).initialize()
    assert fresh.bili_patrol_delegate_to_automation and fresh.bili_patrol_fallback_hours == 2
    assert (await client.post(path, json={"reset": True})).status_code == 200
    assert not svc.s.bili_patrol_delegate_to_automation and svc.s.bili_patrol_fallback_hours == 4


async def test_lost_offer_response_cannot_double_select(patrol):
    svc, engine, *_ = patrol
    exchange = engine.client.bili_patrol_exchange

    async def lost_response(candidates=None):
        ack = await exchange(candidates)
        if candidates:
            raise PluginRpcError("plugin_rpc_timeout")
        return ack

    engine.client.bili_patrol_exchange = lost_response
    assert (await engine.run_once())["reason"] == "automation_delegated"
    assert not paid(engine)
    assert len(await bili_automation.pending(svc.automation_bridge, NOW)) == 2
    assert (await ingest(svc, result(), result(BV2, "skipped")))["applied"] == 2
    assert (await engine.run_once())["status"] == "empty"
    assert not paid(engine)


async def test_corrupt_batch_cannot_block_local_selection(patrol):
    svc, engine, *_ = patrol
    assert (await engine.run_once())["reason"] == "automation_delegated"
    async with svc.store.transaction():
        await svc.store.db.execute("UPDATE automation_bili_patrol SET payload=?", (b"invalid",))
    assert not await bili_automation.pending(svc.automation_bridge, NOW)
    assert (await ingest(svc, result()))["rejected"] == 1 and not svc.ai.calls
    assert (await engine.run_once())["learned"] == 1
    assert [c[0] for c in paid(engine)] == ["screen", "generate", "video_analyze"]


async def test_restricted_video_not_staged_or_exported(patrol, monkeypatch):
    svc, engine, *_ = patrol
    request = engine._request

    async def restricted(path, params=None, **kw):
        data = await request(path, params, **kw)
        if path == "/x/web-interface/view" and params["bvid"] == BV1:
            return {**data, "rights": {"pay": 1}, "title": "限定内容"}
        return data

    monkeypatch.setattr(engine, "_request", restricted)
    assert (await engine.run_once())["reason"] == "automation_delegated"
    export = await svc.automation_bridge.build_export_payload(now=NOW)
    assert BV1 not in str(export) and "限定内容" not in str(export)
    assert [r["bvid"] for r in export["bilibili"]["pending_candidates"]] == [BV2]
    assert not paid(engine)
