"""A waking-day itinerary survives restarts and only its future, unclaimed slots can move."""

import asyncio
import json
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from hakimi.life_engine import GROUP_SCRUBBED_INTENT_NOTE, LifeEngine
from hakimi.modules.base import BaseModule, sanitize_sensor_text
from hakimi.planning_journal import PlannerJournal
from hakimi.rest_policy import RestHoursConfig
from hakimi.thinking_policy import ModelSettingsUpdate, preferences
from hakimi.world_observations import overview
from tests.helpers.mc_play_brain import (
    McBrainConfig,
    connect_mc_plugin_on_bus,
    make_mc_node_transport,
)
from tests.test_event_ledger import _FarmModule
from tests.test_planning_journal import setup_model
from tests.test_proactive_dm import dm as dm
from tests.test_proactive_dm import stamp
from tests.test_v20_life_admin import life_api as life_api


def at(clock, day=15):
    return stamp(f"2026-11-{day:02}T{clock}:00")


def activity(clock):
    return {
        "target_module": "bilibili_surf",
        "action_type": "group_chat_share",
        "target_scope": "onebot:40000",
        "intent_note": "分享公开学习心得",
        "at_local_time": clock,
    }


async def waking_day(dm, *, level="medium"):
    engine = dm.service.life_engine
    dm.time[0] = at("07:29")
    await engine.set_rest_policy(RestHoursConfig(rest_hours="23:20-07:30"))
    await dm.store.runtime.set_model_settings(
        dm.service.modules,
        ModelSettingsUpdate(primary_model="hydrogen", levels={"world.morning": level}),
    )
    async with dm.store.transaction():
        await dm.store.db.execute(
            "UPDATE life_planner_clock SET next_at=?,explore_at=?", (at("13:00"), at("20:00"))
        )
    await engine.planner.initialize()
    return engine


@pytest.mark.parametrize(
    "source",
    [
        "module",
        "checkpoint",
        "clean_checkpoint",
        "owner",
        "boundowner",
        "agenda",
        "public",
        "empty",
    ],
)
async def test_planner_keeps_private_context_out_of_group_tickets(dm, monkeypatch, source):
    engine = await waking_day(dm)
    dm.time[0] = at("07:30")
    marker = "合成测试内容"
    private = source not in {"public", "empty", "clean_checkpoint"}

    class ContextModule(BaseModule):
        module_id = "research"
        display_name = "研究"
        capabilities = ("owner_context_only",)

        async def _raw_sensor_summary(self):
            return "待命"

        async def context_data(self, **kwargs):
            return {"result": marker} if source in {"module", "checkpoint"} else {}

    dm.service.modules.register(ContextModule(engine.s))
    if source in {"owner", "boundowner", "agenda", "public"}:
        scope = {
            "agenda": "owner:20000",
            "owner": "owner:20000",
            "boundowner": "boundowner:sample",
            "public": "",
        }[source]
        async with dm.store.transaction():
            await dm.store.db.execute(
                "INSERT INTO scheduled_intents(id,created_at,execute_after,expire_at,"
                "target_module,target_scope,action_type,action_name,intent_note_json,status,"
                "updated_at,origin,gate_condition_json) "
                "VALUES ('past',?,?,?,'qq_social',?,'speak','qq.speak',?,'done',?,'planner',?)",
                (
                    dm.clock() - 1,
                    dm.clock(),
                    dm.clock() + 300,
                    scope,
                    json.dumps({"note": marker}),
                    dm.clock() - (90000 if source == "agenda" else 1),
                    json.dumps({"private_note": False} if source == "public" else {}),
                ),
            )
            if source == "agenda":
                await dm.store.db.execute(
                    "INSERT INTO life_agenda_items VALUES ('2026-11-15','past')"
                )

    fake = setup_model(dm, intents=[{**activity("09:00"), "intent_note": marker}])
    if source in {"checkpoint", "clean_checkpoint"}:

        async def interrupt(*args, **kwargs):
            raise RuntimeError("after checkpoint")

        with monkeypatch.context() as patch:
            patch.setattr(engine.planner.journal, "commit", interrupt)
            with pytest.raises(RuntimeError, match="after checkpoint"):
                await engine.trigger_plan_once()
        dm.service.modules.unregister("research")
        if source == "clean_checkpoint":
            await dm.service.event_ledger.post(
                "owner_chat", "reminder", "恢复后新建", visibility="owner_private", now=dm.clock()
            )
        engine = LifeEngine(dm.service, clock=dm.clock)

    result = await engine.trigger_plan_once()
    assert result["intents_enqueued"] == 1
    assert len(fake.calls) == 1
    prompt = fake.calls[0][1]
    assert "owner_recent_context" not in prompt
    if source not in {"empty", "clean_checkpoint"}:
        assert marker in str(prompt)
    note = await dm.store.one(
        "SELECT intent_note_json FROM scheduled_intents WHERE target_scope='onebot:40000'"
    )
    expected = sanitize_sensor_text(GROUP_SCRUBBED_INTENT_NOTE, engine.s) if private else marker
    assert json.loads(note[0])["note"] == expected


@pytest.mark.parametrize("legacy", [True, False])
async def test_unscoped_private_note_stays_out_of_dispatch_agenda_and_history(dm, legacy):
    engine = await waking_day(dm)
    dm.time[0] = at("07:30")
    svc = dm.service
    svc.modules.register(_FarmModule(engine.s))
    marker = "私有测试代号"
    private = await svc.event_ledger.post(
        "owner_chat", "reminder", marker, visibility="owner_private", now=dm.clock()
    )
    choice = {
        "action_name": "farm.harvest",
        "target_scope": "",
        "arguments_json": "{}",
        "intent_note": marker,
        "at_local_time": "16:00",
    }
    first = setup_model(dm, intents=[choice])
    assert (await engine.trigger_plan_once())["intents_enqueued"] == 1
    assert marker in str(first.calls[0][1])
    if legacy:
        async with dm.store.transaction():
            await dm.store.db.execute(
                "UPDATE scheduled_intents SET gate_condition_json='{}' "
                "WHERE action_name='farm.harvest'"
            )
    row = await dm.store.one("SELECT * FROM scheduled_intents WHERE action_name='farm.harvest'")
    assert json.loads(row["intent_note_json"])["note"] == marker
    assert not svc.world_state.intent_from_row(row)["intent_note"]
    assert await svc.event_ledger.consume(private.id, allow_owner_private=True, now=dm.clock())
    dm.time[0] = at("09:00")
    second = setup_model(dm, intents=[activity("11:00")])
    await engine.trigger_plan_once()
    prompt = second.calls[0][1]
    assert any(i["id"] == row["id"] for i in prompt["today_agenda"])
    assert marker not in str(prompt)
    async with dm.store.transaction():
        await dm.store.db.execute(
            "UPDATE scheduled_intents SET status='done', updated_at=? WHERE id=?",
            (dm.clock(), row["id"]),
        )
    done = await engine.planner._recent_completed_intents(dm.clock())
    assert done and marker not in str(done)


@pytest.mark.parametrize("action,field", [("mc.connect", "intent"), ("mc.build_plan", "topic")])
@pytest.mark.parametrize("private", [True, False])
async def test_mc_planner_free_text_obeys_original_context(dm, private, action, field):
    engine = await waking_day(dm)
    dm.time[0] = at("10:00")
    svc = dm.service
    svc.modules.unregister("minecraft")
    svc.plugin_bus.clock = dm.clock
    svc.node_transport = make_mc_node_transport()
    marker = "建造空中花园"
    if private:
        await svc.event_ledger.post(
            "owner_chat", "reminder", marker, visibility="owner_private", now=dm.clock()
        )
    async with connect_mc_plugin_on_bus(
        svc.plugin_bus,
        clock=dm.clock,
        brain_config=McBrainConfig(pure_virtual_clock=True),
    ):
        intent = {
            "action_name": action,
            "arguments_json": json.dumps({field: marker}),
            "target_scope": "",
            "intent_note": "去看看",
            "at_local_time": "10:02",
        }
        fake = setup_model(dm, intents=[intent])
        result = await engine.trigger_plan_once()
        actions = {a["name"]: a["arguments"] for a in fake.calls[0][1]["available_actions"]}
        assert (field in actions[action]) is not private
        assert result["intents_enqueued"] == int(not private)
        if private:
            assert not await dm.store.one("SELECT * FROM scheduled_intents")
        else:
            row = await dm.store.one("SELECT arguments_json FROM scheduled_intents")
            assert json.loads(row[0])[field] == marker


@pytest.mark.parametrize("legacy", [True, False])
async def test_pending_plan_checks_free_text_before_dispatch_after_restart(dm, legacy):
    engine = await waking_day(dm)
    dm.time[0] = at("10:00")
    svc = dm.service
    svc.modules.unregister("minecraft")
    svc.plugin_bus.clock = dm.clock
    svc.node_transport = make_mc_node_transport()
    topic = "搭建林间小屋"
    async with connect_mc_plugin_on_bus(
        svc.plugin_bus,
        clock=dm.clock,
        brain_config=McBrainConfig(pure_virtual_clock=True),
    ):
        setup_model(
            dm,
            intents=[
                {
                    "action_name": "mc.build_plan",
                    "arguments_json": json.dumps({"topic": topic}),
                    "target_scope": "",
                    "intent_note": topic,
                    "at_local_time": "10:02",
                }
            ],
        )
        assert (await engine.trigger_plan_once())["intents_enqueued"] == 1
        if legacy:
            async with dm.store.transaction():
                await dm.store.db.execute(
                    "UPDATE scheduled_intents SET gate_condition_json='{}' WHERE origin='planner'"
                )
        dm.time[0] = at("10:03")
        svc.life_engine = LifeEngine(svc, clock=dm.clock)
        await svc.life_engine.initialize()
        result = await svc.life_engine.tick_gatekeeper_once(now=dm.clock())
        assert result["executed"] == int(not legacy)
        assert (topic in str(svc.node_transport.calls)) is not legacy
        if legacy:
            assert result["outcomes"] == {"gated_skip": 1}
            assert topic not in str(await svc.event_ledger.read(now=dm.clock()))
            assert topic not in str(
                await svc.automation_bridge.build_export_payload(now=dm.clock())
            )


@pytest.mark.parametrize("legacy", [True, False])
async def test_group_plan_provenance_survives_restart(dm, message, monkeypatch, legacy):
    from hakimi.bot_server import assemble_chat_input
    from tests.test_social_integration import group

    engine = await waking_day(dm)
    dm.time[0] = at("10:00")
    svc = dm.service
    marker = "茶会改到周五"
    fake = setup_model(dm, intents=[dict(activity("10:02"), intent_note=marker)])
    fake.plan_json = json.dumps({**json.loads(fake.plan_json), "mood": marker})
    if legacy:
        write_event = svc.diary.world_event

        async def old_event(key, *args, **kwargs):
            return await write_event(
                key.replace("life-block:public:", "life-block:"), *args, **kwargs
            )

        monkeypatch.setattr(svc.diary, "world_event", old_event)
    assert (await engine.trigger_plan_once())["intents_enqueued"] == 1
    if legacy:
        async with dm.store.transaction():
            await dm.store.db.execute(
                "UPDATE scheduled_intents SET gate_condition_json='{}' WHERE origin='planner'"
            )
    dm.time[0] = at("10:03")
    svc.life_engine = LifeEngine(svc, clock=dm.clock)
    await svc.life_engine.initialize()
    planner = svc.life_engine.planner
    agenda = await planner.agenda_context(planner.calendar(dm.local().date()), dm.clock(), False)
    assert (marker in str(agenda["today_agenda"])) is not legacy
    export = await svc.automation_bridge.build_export_payload(now=dm.clock())
    assert (marker in str(export["patrol_diary"])) is not legacy
    for i in range(7):
        msg = group(
            message,
            event_id=f"grp{i}",
            user_id=str(31000 + i),
            created_at=dm.clock() - 120 + i * 10,
        )
        svc.hot.observe(msg)
    assert (await svc.life_engine.tick_gatekeeper_once(now=dm.clock()))["executed"] == 1
    payload = next(call[1] for call in fake.calls if call[0] == "generate")
    assert (marker in assemble_chat_input(payload, msg, svc.s)) is not legacy


async def test_planner_rechecks_legacy_directed_events_before_use(dm):
    engine = await waking_day(dm)
    dm.time[0] = at("10:00")
    svc = dm.service
    ledger = svc.event_ledger
    kind = "hands_task_completed"
    pulse = await svc.world_state.publish_event(
        "hands", kind, {"reply_scope": "owner:20000", "result_excerpt": "私聊脉冲"}, now=dm.clock()
    )
    for scope, summary in (
        ("owner:20000", "私聊工单"),
        ("", "旧版工单"),
        ("onebot:40000", "群工单"),
    ):
        await ledger.post(
            "hands", kind, summary, payload={"reply_scope": scope} if scope else {}, now=dm.clock()
        )
    fake = setup_model(dm, intents=[])
    await engine.trigger_plan_once()
    prompt = str(fake.calls[0][1])
    assert "私聊脉冲" not in prompt
    assert (await dm.store.one("SELECT consumed FROM global_events WHERE id=?", (pulse.id,)))[0]
    assert [ev.summary for ev in await ledger.read(now=dm.clock())] == ["群工单"]
    assert "私聊工单" not in prompt and "旧版工单" not in prompt
    assert "群工单" in prompt


@pytest.mark.parametrize("private", [True, False])
async def test_private_plan_cannot_publish_free_text_mood_or_signature(dm, monkeypatch, private):
    engine = await waking_day(dm)
    dm.time[0] = at("10:00")
    svc = dm.service
    marker = "茶会改到周五"
    if private:
        await svc.event_ledger.post(
            "owner_chat", "commitment", marker, visibility="owner_private", now=dm.clock()
        )
    fake = setup_model(dm, intents=[activity("15:00")])
    fake.plan_json = json.dumps(
        {**json.loads(fake.plan_json), "mood": marker, "mood_longnick": marker}
    )
    presence = AsyncMock()
    monkeypatch.setattr(svc.modules, "apply_presence", presence)
    res = await engine.trigger_plan_once()
    ticket = await dm.store.one(
        "SELECT mood FROM scheduled_intents WHERE target_scope='onebot:40000'"
    )
    expected = "calm" if private else marker
    assert ticket["mood"] == res["mood"] == expected
    if private:
        presence.assert_not_awaited()
        export = await svc.automation_bridge.build_export_payload(now=dm.clock())
        assert marker not in str(export)
    else:
        presence.assert_awaited_once_with(marker, kind="life_block")


async def test_wake_anchors_to_sleep_end_not_quiet_end_and_covers_whole_day(dm):
    engine = await waking_day(dm, level="high")
    fake = setup_model(
        dm, intents=[activity(t) for t in ("09:30", "13:00", "16:00", "21:00", "08:15", "22:30")]
    )
    assert engine.planner.next_plan_at == at("07:30")
    assert (await engine.trigger_plan_once(automatic=True))["status"] == "scheduled"
    assert not fake.calls
    dm.time[0] += 60
    result = await engine.trigger_plan_once(automatic=True)
    assert (result["planning_mode"], result["intents_enqueued"]) == ("morning", 5)
    _, payload, _, kwargs = fake.calls[0]
    assert kwargs["morning_thinking"] == "high" and kwargs["budget_lane"] == "proactive"
    assert payload["activity_windows"] == [["07:30", "23:20"]]
    assert payload["today_agenda"] == []
    assert {"action": "qq.owner_digest", "time": "23:05"} in payload["reserved_activities"]
    data = await overview(dm.store, dm.clock(), "Asia/Shanghai")
    assert [row["execute_after"] for row in data["agenda"]] == [
        at(t) for t in ("09:30", "13:00", "16:00", "21:00", "22:30")
    ]
    assert data["morning_plan"]["reasons"] == {"window_expired": 1}
    assert data["morning_plan"]["thinking_level"] == "high"
    assert not dm.service.sender.onebot.calls
    for _ in range(2):
        reboot = LifeEngine(dm.service, clock=dm.clock)
        await reboot.initialize()
        assert preferences(reboot.s).scene_levels["world.morning"] == "high"
        assert (await reboot.trigger_plan_once(automatic=True))["status"] == "scheduled"
    assert len(fake.calls) == 1
    dm.time[0] = at("10:00", day=16)  # slept through the next wake, prior signature unchanged
    assert (await reboot.trigger_plan_once(automatic=True))["planning_mode"] == "morning"
    assert len(fake.calls) == 2
    assert await dm.store.one(
        "SELECT 1 FROM life_plan_runs WHERE trigger='morning' AND day='2026-11-16'"
    )


async def test_event_revises_only_future_agenda_and_preserves_other_sources(dm, monkeypatch):
    engine = await waking_day(dm)
    dm.time[0] = at("09:00")
    fake = setup_model(
        dm, intents=[activity(t) for t in ("10:00", "14:00", "16:00", "17:00", "18:00", "19:00")]
    )
    morning = await engine.trigger_plan_once()
    past, move, cancel, invalid, claimed, keep = morning["intent_ids"]
    assert fake.calls[0][3]["morning_thinking"] == "medium"
    ws = dm.service.world_state
    assert await ws.mark_intent(past, "done", now=at("10:00"))
    external = await ws.enqueue_intent(
        {
            "target_module": "example",
            "action_type": "fixed",
            "origin": "timer",
            "execute_after": at("15:00"),
            "expire_at": at("15:30"),
            "intent_note": "独立定时任务",
        }
    )
    dm.time[0] = at("10:05")
    await ws.publish_event("minecraft", "discovery", {}, importance="high", now=dm.clock())
    dm.time[0] += 6
    changes = [
        {"intent_id": move, "operation": "move", "at_local_time": "20:30"},
        {"intent_id": cancel, "operation": "cancel"},
        {"intent_id": invalid, "operation": "move", "at_local_time": "23:45"},
        {"intent_id": claimed, "operation": "cancel"},
        {"intent_id": past, "operation": "cancel"},
        {"intent_id": external, "operation": "cancel"},
    ]
    fake.plan_json = json.dumps(
        {
            **json.loads(fake.plan_json),
            "intents": [activity("12:15"), activity("19:00")],
            "agenda_changes": changes,
        }
    )
    commit = engine.planner.journal.commit

    async def concurrent_claim(*args, **kwargs):
        assert await ws.claim(claimed, at("18:00"))
        return await commit(*args, **kwargs)

    monkeypatch.setattr(engine.planner.journal, "commit", concurrent_claim)
    revision = await engine.trigger_plan_once(automatic=True)
    assert revision["planning_mode"] == "revision" and revision["intents_enqueued"] == 1
    payload = fake.calls[1][1]
    assert payload["planning_mode"] == "revision" and fake.calls[1][3]["morning_thinking"] is None
    assert {i["id"] for i in payload["today_agenda"]} == set(morning["intent_ids"])
    data = await overview(dm.store, dm.clock(), "Asia/Shanghai")
    items = {i["id"]: i for i in data["agenda"]}
    assert items[past]["status"] == "done" and items[claimed]["status"] == "executing"
    assert items[move]["execute_after"] == at("20:30")
    assert items[cancel]["result_reason"] == "agenda_cancelled"
    assert items[invalid]["execute_after"] == at("17:00") and items[keep]["status"] == "pending"
    assert external not in items
    assert (await dm.store.one("SELECT status FROM scheduled_intents WHERE id=?", (external,)))[
        0
    ] == "pending"
    latest = data["recent_plans"][0]
    assert latest["trigger"] == "milestone" and latest["outcome"] == "agenda_revised"
    assert (latest["candidates"], latest["accepted"]) == (8, 3)
    assert latest["reasons"] == {
        "agenda_item_unavailable": 3,
        "invalid_agenda_time": 1,
        "agenda_moved": 1,
        "agenda_cancelled": 1,
        "agenda_duplicate": 1,
    }


async def test_morning_checkpoint_recovered_during_quiet_and_not_generated_twice(dm, monkeypatch):
    engine = await waking_day(dm)
    fake = setup_model(dm, intents=[activity("09:00")])
    dm.time[0] = at("07:30")
    commit = engine.planner.journal.commit
    entered, release = asyncio.Event(), asyncio.Event()

    async def interrupted(*args, **kwargs):
        entered.set()
        await release.wait()
        raise RuntimeError("power cut")

    monkeypatch.setattr(engine.planner.journal, "commit", interrupted)
    first = asyncio.create_task(engine.trigger_plan_once(automatic=True))
    async with asyncio.timeout(5):
        await entered.wait()
        manual = asyncio.create_task(engine.trigger_plan_once())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(RuntimeError, match="power cut"):
            await first
        with pytest.raises(RuntimeError, match="power cut"):
            await manual
    monkeypatch.setattr(engine.planner.journal, "commit", commit)
    dm.time[0] += 30
    reboot = LifeEngine(dm.service, clock=dm.clock)
    result = await reboot.trigger_plan_once(automatic=True)
    assert result["planning_mode"] == "morning" and result["intents_enqueued"] == 1
    assert len(fake.calls) == 1
    assert (await reboot.trigger_plan_once(automatic=True))["status"] == "scheduled"
    assert (await dm.store.one("SELECT COUNT(*) FROM life_plan_runs WHERE trigger='morning'"))[
        0
    ] == 1


async def test_disabling_sleep_makes_midnight_eligible_for_a_single_daily_plan(dm):
    engine = await waking_day(dm)
    dm.time[0] = at("00:05", day=16)
    await engine.set_rest_policy(RestHoursConfig(enabled=False))
    await engine.set_config({"active_hours": "08:45-02:00", "quiet_hours": "03:00-06:00"})
    fake = setup_model(dm, intents=[])
    result = await engine.trigger_plan_once(automatic=True)
    assert result["planning_mode"] == "morning" and len(fake.calls) == 1
    assert (await engine.trigger_plan_once(automatic=True))["status"] == "scheduled"


async def test_manual_and_timer_get_the_same_itinerary_while_model_is_busy(dm, monkeypatch):
    engine = await waking_day(dm)
    fake = setup_model(dm, intents=[activity("18:00")])
    dm.time[0] = at("07:30")
    started, release = asyncio.Event(), asyncio.Event()
    generate = fake.generate

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return await generate(*args, **kwargs)

    monkeypatch.setattr(fake, "generate", delayed)
    async with asyncio.timeout(5):
        timer = asyncio.create_task(engine.trigger_plan_once(automatic=True))
        await started.wait()
        manual = asyncio.create_task(engine.trigger_plan_once())
        await asyncio.sleep(0)
        release.set()
        first, second = await asyncio.gather(timer, manual)
    assert first == second and len(first["intent_ids"]) == len(fake.calls) == 1


async def test_admin_persists_only_supported_morning_levels(life_api):
    app, client, _ = life_api
    url = "/admin/api/models"
    for level, code in [("low", 400), ("high", 200)]:
        response = await client.put(
            url, json={"primary_model": "hydrogen", "levels": {"world.morning": level}}
        )
        assert response.status_code == code
    svc = app.state.service
    await svc.store.runtime.load_config()
    assert preferences(svc.s).scene_levels["world.morning"] == "high"


async def test_upgrade_and_backup_keep_old_queue_identity_without_adopting_rule_work(dm, tmp_path):
    engine = await waking_day(dm)
    dm.time[0] = at("09:00")
    setup_model(dm, intents=[activity("17:00"), activity("19:00")])
    keep, other = (await engine.trigger_plan_once())["intent_ids"]
    async with dm.store.transaction():
        await dm.store.db.execute("UPDATE life_plan_runs SET trigger='manual'")
        await dm.store.db.execute("UPDATE scheduled_intents SET origin='rule' WHERE id=?", (other,))
        await dm.store.db.execute("DROP TABLE life_agenda_items")
        await dm.store.db.execute("DROP INDEX life_one_morning")
        await dm.store.db.execute("ALTER TABLE life_plan_runs DROP COLUMN thinking_level")
    for _ in range(2):
        await PlannerJournal(dm.store).initialize(dm.clock())
    data = await overview(dm.store, dm.clock(), "Asia/Shanghai")
    assert [r["id"] for r in data["agenda"]] == [keep] and data["morning_plan"] is None
    snapshot = tmp_path / "restored.sqlite3"
    async with dm.store.lock:
        await dm.store.db.execute("VACUUM INTO ?", (str(snapshot),))
    async with aiosqlite.connect(snapshot) as copy:
        assert await copy.execute_fetchall("PRAGMA integrity_check") == [("ok",)]
        assert await copy.execute_fetchall("SELECT day,intent_id FROM life_agenda_items") == [
            ("2026-11-15", keep)
        ]
        assert await copy.execute_fetchall("SELECT COUNT(*) FROM scheduled_intents") == [(2,)]


async def test_near_horizon_summary_avoids_double_query_and_wakes_when_near_window_empties(
    dm, monkeypatch
):
    import hakimi.life_engine as life_engine_mod

    engine = await waking_day(dm)
    dm.time[0] = at("09:00")
    await dm.service.world_state.experience.touch_owner(dm.clock())
    await dm.service.world_state.update_state(energy=80, boredom=20)
    fake = setup_model(dm, intents=[activity("09:30"), activity("18:00")])

    morning = await engine.trigger_plan_once(now=dm.clock())
    assert morning["intents_enqueued"] == 2
    assert fake.calls[0][1]["near_horizon"] == {
        "window_hours": 3,
        "window_end": "12:00",
        "pending_count": 0,
        "has_pending": False,
        "awake_minutes_left": 180,
    }
    near_id, far_id = morning["intent_ids"]

    # Agenda context reuses precomputed near_horizon without a second agenda_items query
    query_calls = 0
    orig_agenda_items = life_engine_mod.agenda_items

    async def spy_agenda_items(*args, **kwargs):
        nonlocal query_calls
        query_calls += 1
        return await orig_agenda_items(*args, **kwargs)

    monkeypatch.setattr(life_engine_mod, "agenda_items", spy_agenda_items)
    cal = engine.planner.calendar(engine.planner._local(dm.clock()).date())
    ctx_standalone = await engine.planner.agenda_context(cal, dm.clock(), False)
    assert query_calls == 1
    assert ctx_standalone["near_horizon"]["pending_count"] == 1
    assert ctx_standalone["near_horizon"]["has_pending"] is True

    query_calls = 0
    pre = await engine.planner._near_horizon_summary(cal, dm.clock())
    assert query_calls == 1
    ctx_pre = await engine.planner.agenda_context(cal, dm.clock(), False, near_horizon=pre)
    assert query_calls == 2  # 1 in _near_horizon_summary + 1 in agenda_context, never 3
    assert ctx_pre["near_horizon"] == pre
    monkeypatch.setattr(life_engine_mod, "agenda_items", orig_agenda_items)

    # Automatic tick while near-horizon 09:30 item is still pending hits unchanged_state
    dm.time[0] = at("09:20")
    async with dm.store.transaction():
        await dm.store.db.execute("UPDATE life_planner_clock SET next_at=?", (dm.time[0],))
    await engine.planner.sync_wake(dm.clock())
    skip_res = await engine.trigger_plan_once(now=dm.clock(), automatic=True)
    assert skip_res["reason"] == "unchanged_state"
    assert len(fake.calls) == 1

    # Once 09:30 finishes, 18:00 is still pending later, but 3h near_horizon is empty -> wakes!
    assert await dm.service.world_state.mark_intent(near_id, "done", now=at("09:35"))
    dm.time[0] = at("10:30")
    async with dm.store.transaction():
        await dm.store.db.execute("UPDATE life_planner_clock SET next_at=?", (dm.time[0],))
    await engine.planner.sync_wake(dm.clock())
    wake_res = await engine.trigger_plan_once(now=dm.clock(), automatic=True)
    assert wake_res["status"] == "planned" and len(fake.calls) == 2
    assert fake.calls[1][1]["near_horizon"] == {
        "window_hours": 3,
        "window_end": "13:30",
        "pending_count": 0,
        "has_pending": False,
        "awake_minutes_left": 180,
    }
    latest = (await overview(dm.store, dm.clock(), "Asia/Shanghai"))["recent_plans"][0]
    assert latest["trigger"] == "opportunities_changed"
    assert far_id in {i["id"] for i in fake.calls[1][1]["today_agenda"]}


async def test_near_horizon_post_signature_tracks_cancellations_moves_and_bedtime_cap(dm):
    engine = await waking_day(dm)
    dm.time[0] = at("09:00")
    await dm.service.world_state.experience.touch_owner(dm.clock())
    await dm.service.world_state.update_state(energy=80, boredom=20)
    fake = setup_model(dm, intents=[activity("10:30"), activity("18:00")])
    morning = await engine.trigger_plan_once(now=dm.clock())
    near_id, far_id = morning["intent_ids"]

    # 1. Cancelling near_id via agenda_changes commits post_near_has_pending=False
    dm.time[0] = at("10:00")
    fake.plan_json = json.dumps(
        {
            **json.loads(fake.plan_json),
            "intents": [],
            "agenda_changes": [{"intent_id": near_id, "operation": "cancel"}],
        }
    )
    await engine.trigger_plan_once(now=dm.clock())
    dm.time[0] = at("11:05")
    await dm.service.world_state.update_state(boredom=20)
    async with dm.store.transaction():
        await dm.store.db.execute("UPDATE life_planner_clock SET next_at=?", (dm.time[0],))
    await engine.planner.sync_wake(dm.clock())
    # Should stay unchanged_state since final_signature recorded has_pending=False
    res_quiet = await engine.trigger_plan_once(now=dm.clock(), automatic=True)
    assert res_quiet["reason"] == "unchanged_state"

    # 2. Moving far_id (18:00) INTO near horizon (12:00 at 11:10) sets post_near_has_pending=True
    dm.time[0] = at("11:10")
    fake.plan_json = json.dumps(
        {
            **json.loads(fake.plan_json),
            "intents": [],
            "agenda_changes": [
                {"intent_id": far_id, "operation": "move", "at_local_time": "12:00"}
            ],
        }
    )
    await engine.trigger_plan_once(now=dm.clock())
    dm.time[0] = at("11:45")
    await dm.service.world_state.update_state(boredom=20)
    async with dm.store.transaction():
        await dm.store.db.execute("UPDATE life_planner_clock SET next_at=?", (dm.time[0],))
    await engine.planner.sync_wake(dm.clock())
    res_quiet_in = await engine.trigger_plan_once(now=dm.clock(), automatic=True)
    assert res_quiet_in["reason"] == "unchanged_state"

    # 3. Moving far_id OUT of near horizon (12:00 -> 19:00) sets post_near_has_pending=False
    dm.time[0] = at("11:50")
    fake.plan_json = json.dumps(
        {
            **json.loads(fake.plan_json),
            "intents": [],
            "agenda_changes": [
                {"intent_id": far_id, "operation": "move", "at_local_time": "19:00"}
            ],
        }
    )
    await engine.trigger_plan_once(now=dm.clock())
    dm.time[0] = at("12:55")
    await dm.service.world_state.update_state(boredom=20)
    async with dm.store.transaction():
        await dm.store.db.execute("UPDATE life_planner_clock SET next_at=?", (dm.time[0],))
    await engine.planner.sync_wake(dm.clock())
    res_quiet_out = await engine.trigger_plan_once(now=dm.clock(), automatic=True)
    assert res_quiet_out["reason"] == "unchanged_state"

    # 4. Near bedtime (22:00, rest_hours 23:20-07:30) awake_minutes_left is 80
    cal = engine.planner.calendar(engine.planner._local(at("22:00")).date())
    bedtime_near = await engine.planner._near_horizon_summary(cal, at("22:00"))
    assert bedtime_near["awake_minutes_left"] == 80
    assert bedtime_near["window_end"] == "01:00"


def test_bounded_plan_argument_accepts_pydantic_v2_nullable_scalars_and_default_factory():
    from pydantic import BaseModel, Field

    from hakimi.life_engine_config import _bounded_plan_argument, _has_free_text_arguments

    class _ScheduleArgs(BaseModel):
        weekday: int | None = None
        tags: list[str] = Field(default_factory=list)

    schema = _ScheduleArgs.model_json_schema()["properties"]
    assert _bounded_plan_argument(schema["weekday"]) is True
    assert _bounded_plan_argument(schema["tags"]) is False

    # Passing nullable weekday and materialized empty default_factory tags must be allowed.
    args = _ScheduleArgs.model_validate({"weekday": 3, "tags": []})
    assert _has_free_text_arguments(args) is False
    args_with_text = _ScheduleArgs.model_validate({"weekday": 3, "tags": ["secret"]})
    assert _has_free_text_arguments(args_with_text) is True
