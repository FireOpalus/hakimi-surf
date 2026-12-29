"""Public daily plans through the same calendar, catalog, journal and gatekeeper."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from hakimi.automation_bridge import MAX_EXPORT_BYTES, WorldRevisionPlanItem
from hakimi.life_engine import LifeEngine, LifeEngineConfig
from hakimi.rest_policy import RestHoursConfig
from hakimi.security import Rejected
from hakimi.world_observations import overview
from tests.test_event_ledger import _FarmModule
from tests.test_life_agenda import at, waking_day
from tests.test_planning_journal import setup_model
from tests.test_proactive_dm import dm as dm


def intent(**changes):
    return {
        "action_name": "farm.harvest",
        "intent_note": "收获成熟的草莓",
        "at_local_time": "12:00",
        **changes,
    }


def item(**changes):
    return {
        "kind": "world_morning_plan",
        "day": "2026-11-15",
        "id": "plan.15",
        "created_at": "2026-11-14T22:00:00+08:00",
        "plan": {
            "current_module": "farm",
            "focus_level": "LOW",
            "mood": "curious",
            "intents": [intent()],
            **changes,
        },
    }


async def ingest(dm, entry):
    dm.s.automation_bridge_enabled = True
    return await dm.service.automation_bridge.ingest_payload(
        {"schema_version": 1, "items": [entry]}, now=at("22:01", day=14)
    )


def revision(**changes):
    return {
        "id": "revision.15",
        "kind": "world_revision_plan",
        "day": "2026-11-15",
        "created_at": "2026-11-15T13:00:00+08:00",
        "plan": item(intents=[intent(at_local_time="17:30")])["plan"],
        **changes,
    }


async def send_revision(dm, *entries):
    dm.s.automation_bridge_enabled = True
    bridge = dm.service.automation_bridge
    bridge.clock = dm.clock
    return await bridge.ingest_payload({"schema_version": 1, "items": list(entries)})


async def after_morning(dm, *times):
    engine = await waking_day(dm)
    dm.service.modules.register(_FarmModule(dm.s))
    dm.time[0] = at("12:55")
    await dm.service.world_state.experience.touch_owner(dm.clock())
    await dm.service.world_state.update_state(energy=80, boredom=20)
    fake = setup_model(dm, intents=[intent(at_local_time=t) for t in times])
    morning = await engine.trigger_plan_once(automatic=True)
    assert morning["planning_mode"] == "morning" and len(morning["intent_ids"]) == len(times)
    fake.calls.clear()
    dm.time[0] = at("13:00")
    return engine, fake, morning["intent_ids"]


async def add_agenda(dm, **fields):
    key = await dm.service.world_state.enqueue_intent(
        {
            "origin": "planner",
            "target_module": "farm",
            "action_type": "farm.harvest",
            "action_name": "farm.harvest",
            "intent_note": "内部标记",
            "gate_condition": {"private_note": False},
            "execute_after": at("18:00"),
            "expire_at": at("19:00"),
            **fields,
        }
    )
    async with dm.store.transaction():
        await dm.store.db.execute("INSERT INTO life_agenda_items VALUES ('2026-11-15',?)", (key,))
    return key


class PrivateFarm(_FarmModule):
    module_id = "restricted"
    capabilities = ("owner_context_only",)
    session_exit_action = "restricted.work"

    def actions(self):
        return (replace(super().actions()[0], name="restricted.work"),)


async def protected_items(dm):
    dm.service.modules.register(PrivateFarm(dm.s))
    catalog = dm.service.modules.catalog
    assert catalog.actions["qq.owner_digest"].owner_only
    return [
        await add_agenda(dm, target_scope="owner:20000"),
        await add_agenda(dm, target_scope="boundowner:opaque"),
        await add_agenda(dm, target_scope="private:33333"),
        await add_agenda(dm, gate_condition={"private_note": True}),
        await add_agenda(dm, target_module="restricted", action_name="restricted.work"),
        await add_agenda(
            dm, target_module=catalog.owners["qq.owner_digest"], action_name="qq.owner_digest"
        ),
    ]


async def test_export_tomorrow_catalog_and_ledger_never_open_owner_data(dm, monkeypatch):
    engine = await waking_day(dm)
    svc = dm.service
    svc.modules.register(_FarmModule(dm.s))
    now = at("22:00", day=14)
    event = await svc.event_ledger.post(
        "owner_chat", "promise", "绝密内容", visibility="owner_private", now=now
    )
    await svc.event_ledger.post(
        "farm", "harvest", "草莓熟了", payload={"hint": "完整载荷"}, now=now
    )
    await svc.event_ledger.post("farm", "expired", "过期提醒", now=now - 10 * 86400, ttl_seconds=60)
    original = dm.store.vault.open
    contexts = []

    def traced(ctx, cipher):
        contexts.append(ctx)
        return original(ctx, cipher)

    monkeypatch.setattr(dm.store.vault, "open", traced)
    data = await svc.automation_bridge.build_export_payload(now=now)
    block = data["world_state"]["tomorrow_planning"]
    assert block["day"] == "2026-11-15" and block["activity_windows"] == [["07:30", "23:20"]]
    assert f"event-ledger:{event.id}" not in contexts
    assert "绝密内容" not in str(data) and "完整载荷" not in str(block)
    assert [r["summary"] for r in block["public_ledger"]] == ["草莓熟了"]
    assert "farm.harvest" in {r["name"] for r in block["offered"]}
    assert all(set(r) == {"name", "module", "description"} for r in block["offered"])
    assert not svc.ai.calls
    await engine.set_config({"action_modes": {"farm.harvest": "off"}})
    assert "farm.harvest" not in str(
        (await svc.automation_bridge.build_export_payload(now=now))["world_state"][
            "tomorrow_planning"
        ]
    )


async def test_offline_morning_filters_against_live_actions_windows_and_recovers(dm, monkeypatch):
    engine = await waking_day(dm)
    svc = dm.service
    svc.modules.register(_FarmModule(dm.s))
    dm.time[0] = at("07:30")
    entry = item(
        intents=[
            intent(),
            intent(action_name="deleted.play"),
            intent(at_local_time="06:30"),
            intent(arguments_json='{"unknown":1}'),
        ],
        ledger_posts=[{"key": "berries", "summary": "复查农田", "visibility": "public"}],
    )
    assert (await ingest(dm, entry))["applied"] == 1
    assert (await ingest(dm, entry))["skipped"] == 1
    assert [c[0] for c in svc.ai.calls] == ["screen"]
    assert (
        "复查农田".encode() not in (await dm.store.one("SELECT payload FROM automation_staging"))[0]
    )
    await svc.event_ledger.post(
        "owner_chat", "promise", "私人约定", visibility="owner_private", now=dm.clock()
    )
    fake = setup_model(dm, intents=[])
    monkeypatch.setattr(
        engine.planner.journal, "commit", AsyncMock(side_effect=RuntimeError("power cut"))
    )
    with pytest.raises(RuntimeError, match="power cut"):
        await engine.trigger_plan_once(automatic=True)
    assert (await dm.store.one("SELECT payload FROM automation_staging"))[0] is None
    reboot = LifeEngine(svc, clock=dm.clock)
    result = await reboot.trigger_plan_once(automatic=True)
    assert result["source"] == "automation_bridge" and result["intents_enqueued"] == 1
    assert not fake.calls
    row = await dm.store.one("SELECT * FROM life_plan_runs WHERE trigger='morning'")
    assert json.loads(row["reasons"]) == {
        "unknown_action": 1,
        "window_expired": 1,
        "invalid_action": 1,
    }
    assert row["avoided"] == 1 and row["checkpoint"] is None
    cost = (await overview(dm.store, dm.clock(), dm.s.bot_timezone))["morning_plan"]["cost"]
    assert not cost["missing"] and cost["estimated_microdollars"] == 0
    tickets = await dm.store.all("SELECT * FROM scheduled_intents WHERE origin='planner'")
    assert len(tickets) == 1 and tickets[0]["execute_after"] == at("12:00")
    public = await svc.event_ledger.read(now=dm.clock(), event_type="self_memo")
    assert [p.summary for p in public] == ["复查农田"]
    assert public[0].source_module == "automation_bridge"
    assert (await reboot.trigger_plan_once(automatic=True))["status"] == "scheduled"


@pytest.mark.parametrize(
    "reason", ["expired", "cooldown", "time", "missing", "corrupt", "invalid_rest"]
)
async def test_bad_or_late_plan_falls_back_once(dm, reason):
    engine = await waking_day(dm)
    svc = dm.service
    svc.modules.register(_FarmModule(dm.s))
    entry = item()
    if reason == "expired":
        entry["ttl_hours"] = 6
    if reason == "time":
        entry = item(intents=[intent(at_local_time="07:00")])
    if reason == "invalid_rest":
        entry = item(intents=[], rest_minutes=60)
    if reason != "missing":
        assert (await ingest(dm, entry))["applied"] == 1
    if reason == "cooldown":
        spec = engine.catalog.actions["farm.harvest"]
        engine.catalog.actions[spec.name] = replace(spec, unavailable=lambda: "cooldown")
    if reason == "corrupt":
        async with dm.store.transaction():
            await dm.store.db.execute("UPDATE automation_staging SET payload=x'01'")
    fake = setup_model(dm, intents=[])
    dm.time[0] = at("07:30")
    result = await engine.trigger_plan_once(automatic=True)
    assert result["source"] == "llm"
    assert len(fake.calls) == 1 and fake.calls[0][3]["life_plan"]
    assert (await engine.trigger_plan_once(automatic=True))["status"] == "scheduled"


async def test_offline_morning_rest_does_not_need_a_paid_lane(dm, monkeypatch):
    engine = await waking_day(dm)
    for module in dm.service.modules.active():
        await engine.set_module_enabled(module, False)
    dm.time[0] = at("07:30")
    assert (await ingest(dm, item(current_module="idle", intents=[], rest_minutes=20)))[
        "applied"
    ] == 1
    monkeypatch.setattr("hakimi.life_engine.paid_lane_available", lambda *args: False)
    fake = setup_model(dm, intents=[])
    result = await engine.trigger_plan_once(automatic=True)
    assert result["source"] == "automation_bridge" and not fake.calls
    assert dm.store.runtime.day_rest_end(dm.clock()) == dm.clock() + 20 * 60
    assert LifeEngineConfig(planner_min_minutes=480, planner_max_minutes=720)


@pytest.mark.parametrize(
    "changes",
    [
        {"mood": "private note"},
        {"energy": 20},
        {"extra": 1},
        {"focus_level": "medium"},
        {"ledger_posts": [{"visibility": "owner_private", "summary": "不要公开"}]},
        {"ledger_consumes": ["x"]},
        {"agenda_changes": [{"operation": "cancel", "intent_id": "xx"}]},
        {"intents": [intent()] * 7},
        {"intents": [intent(allow_desktop_care=True)]},
        {"intents": [intent(target_scope="owner_dm")]},
        {"intents": [intent(at_local_time="24:00")]},
        {"intents": [intent(arguments_json='{"a":true,"a":1}')]},
        {"intents": [intent(arguments_json="[]")]},
        {"intents": [intent(arguments_json='{"layers":[{"SeSsDaTa":"hidden"}]}')]},
        {"intents": [intent(arguments_json=r'{"layer":{"api\u0020key":"hidden"}}')]},
        {"intents": [intent(unknown_key=1)]},
    ],
)
async def test_morning_plan_rejects_non_public_or_malformed_fields(dm, changes):
    with pytest.raises(Rejected, match="automation_inbox_invalid"):
        await ingest(dm, item(**changes))
    assert not dm.service.ai.calls


async def test_morning_plan_rejects_escaped_secret_before_screen(dm):
    entry = item(intents=[intent(arguments_json=r'{"notes":"SESS\u0044ATA=hidden1234"}')])
    assert (await ingest(dm, entry))["rejected"] == 1
    assert not dm.service.ai.calls


async def test_public_revision_export_never_includes_private_agenda_or_world_details(
    dm, monkeypatch
):
    engine, fake, (pending,) = await after_morning(dm, "17:00")
    svc = dm.service
    hidden = await protected_items(dm)
    hidden.append(await add_agenda(dm, gate_condition={}))
    earlier = await add_agenda(
        dm,
        intent_note="公开活动，联系 @username 详见 https://test.invalid",
        execute_after=at("10:00"),
        expire_at=at("11:00"),
    )
    await svc.world_state.mark_intent(earlier, "done", now=at("10:30"))
    await svc.event_ledger.post("planner", "self_memo", "记得收菜", now=dm.clock())
    private = await svc.event_ledger.post(
        "owner_chat", "sensitive", "私聊原文", visibility="owner_private", now=dm.clock()
    )
    svc.world_state.current = svc.world_state.current.model_copy(
        update={
            "current_module": "farm",
            "focus_level": "MEDIUM",
            "mood": "内部心情",
            "energy": 42,
            "boredom": 9,
            "details": {"private": "内部细节"},
        }
    )
    monkeypatch.setattr(
        engine.planner, "_collect_planning_snapshot", AsyncMock(side_effect=AssertionError)
    )
    real_open = dm.store.vault.open

    def guarded(context, blob):
        assert context != f"event-ledger:{private.id}"
        return real_open(context, blob)

    monkeypatch.setattr(dm.store.vault, "open", guarded)

    payload = await svc.automation_bridge.build_export_payload(now=dm.clock())
    world = payload["world_state"]
    rev = world["today_revision"]
    assert (rev["day"], rev["now_local"]) == ("2026-11-15", "13:00")
    assert rev["activity_windows"] == [["07:30", "23:20"]]
    assert rev["current_state"] == {
        "current_module": "farm",
        "focus_level": "MEDIUM",
        "energy": 42,
        "boredom": 9,
        "day_rest_available": True,
    }
    assert rev["offered"] == world["tomorrow_planning"]["offered"]
    assert rev["public_ledger"] == world["tomorrow_planning"]["public_ledger"]
    assert any(r["summary"] == "记得收菜" for r in rev["public_ledger"])
    assert all(
        r["module"] != "restricted" and r["name"] != "qq.owner_digest" for r in rev["offered"]
    )
    assert {r["id"] for r in rev["today_agenda"]} == {pending, earlier}
    assert rev["today_agenda"][0] == {
        "id": pending,
        "action": "farm.harvest",
        "time": "17:00",
        "status": "pending",
        "note": "收获成熟的草莓",
    }
    assert rev["today_agenda"][1]["status"] == "done"
    assert not any(
        s in str(payload)
        for s in [
            *hidden,
            "私聊原文",
            "内部标记",
            "内部细节",
            "内部心情",
            "test.invalid",
            "@username",
        ]
    )
    assert len(json.dumps(payload, ensure_ascii=False).encode()) <= MAX_EXPORT_BYTES
    assert not fake.calls
    for _ in range(18):
        await add_agenda(dm, intent_note="公开备注" * 40)
    world = (await svc.automation_bridge.build_export_payload(now=dm.clock()))["world_state"]
    assert len(world["today_revision"]["today_agenda"]) == 16
    assert all(len(r["note"]) <= 100 for r in world["today_revision"]["today_agenda"])
    late = await svc.automation_bridge.build_export_payload(now=at("23:30"))
    assert late["world_state"]["today_revision"]["activity_windows"] == []
    rev["today_agenda"] *= 1500
    assert len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_EXPORT_BYTES
    bounded, wire = svc.automation_bridge._bound_and_verify_export(payload)
    assert bounded["truncated"] and len(wire) <= MAX_EXPORT_BYTES
    assert len(bounded["world_state"]["today_revision"]["today_agenda"]) <= 8
    await svc.world_state.update_state(current_module="restricted")
    state = (await svc.automation_bridge.build_export_payload(now=dm.clock()))["world_state"][
        "today_revision"
    ]["current_state"]
    assert state["current_module"] == "idle" and "active_session_exit_action" not in state


@pytest.mark.parametrize(
    "change",
    [
        {"extra": "raw"},
        {"slot": "morning"},
        {"wake_now": 1},
        {"ttl_hours": 0},
        {"ttl_hours": 17},
        {"ttl_hours": True},
        {"plan": item(intents=[intent()] * 4)["plan"]},
        {"plan": item(intents=[intent(target_scope="private:20000")])["plan"]},
        {"plan": item(intents=[intent(target_scope="owner_extra:20000")])["plan"]},
        {"plan": item(intents=[intent(target_scope="boundowner:20000")])["plan"]},
        {"plan": item(intents=[intent(target_scope="onebot:private:123")])["plan"]},
        {"plan": item(intents=[intent(allow_desktop_care=True)])["plan"]},
        {
            "plan": item(intents=[intent(arguments_json='{"nested":{"ADMIN_TOKEN":"demo"}}')])[
                "plan"
            ]
        },
        {"plan": item(ledger_posts=[{"summary": "内部", "visibility": "owner_private"}])["plan"]},
        {"plan": item(ledger_consumes=["x"])["plan"]},
        {"plan": item(energy=3)["plan"]},
        {"plan": item(mood="internal")["plan"]},
        {"plan": item(mood_longnick="心" * 81)["plan"]},
        {"plan": item(agenda_changes=[{"intent_id": "ok", "action": "cancel"}] * 7)["plan"]},
    ],
)
async def test_revision_rejects_bad_schema_before_payment(dm, change):
    dm.time[0] = at("13:00")
    with pytest.raises(Rejected, match="automation_inbox_invalid"):
        await send_revision(dm, revision(**change))
    assert not dm.service.ai.calls


@pytest.mark.parametrize(
    "change",
    [
        {"intent_id": ""},
        {"intent_id": "a" * 65},
        {"intent_id": "unsafe/id"},
        {"action": "drop"},
        {"operation": "cancel"},
        {"note": "私密文本"},
        {"action": "move"},
        {"action": "move", "at_local_time": "24:00"},
        {"at_local_time": "7:50"},
        {"at_local_time": None},
    ],
)
async def test_revision_agenda_change_is_closed(dm, change):
    edit = {"intent_id": "work-1", "action": "cancel", **change}
    with pytest.raises(Rejected, match="automation_inbox_invalid"):
        await send_revision(dm, revision(plan=item(agenda_changes=[edit])["plan"]))
    assert not dm.service.ai.calls


async def test_revision_date_secrets_ttl_slots_and_idempotent_wake(dm, monkeypatch):
    engine, fake, _ = await after_morning(dm)
    planner = engine.planner
    wake = AsyncMock(wraps=planner.request_replan)
    monkeypatch.setattr(planner, "request_replan", wake)
    first = revision()
    parsed = WorldRevisionPlanItem.model_validate(first)
    assert (parsed.ttl_hours, parsed.slot, parsed.wake_now) == (8, "afternoon", True)
    assert parsed.expires(dm.service.automation_bridge.zone) == at("21:00")
    bad = await send_revision(
        dm,
        revision(id="y", day="2026-11-14"),
        revision(id="t", day="2026-11-16"),
        revision(
            id="secret",
            plan=item(agenda_changes=[{"intent_id": "ADMIN_TOKEN:private", "action": "cancel"}])[
                "plan"
            ],
        ),
    )
    assert bad["rejected"] == 3 and not fake.calls
    assert (await send_revision(dm, first))["applied"] == 1
    assert (await send_revision(dm, first))["skipped"] == 1
    assert (await send_revision(dm, revision(id="older", created_at="2026-11-15T12:59:59+08:00")))[
        "skipped"
    ] == 1
    wake.assert_awaited_once_with(delay_seconds=15.0)
    assert planner.next_plan_at == dm.clock() + 15
    row = await dm.store.one("SELECT * FROM automation_staging WHERE kind='world_revision_plan'")
    assert row["item_id"] == first["id"] and row["slot"] == "afternoon"
    assert "收获成熟".encode() not in row["payload"]
    dm.time[0] = at("22:30")
    evening = revision(
        id="late",
        slot="evening",
        ttl_hours=16,
        created_at="2026-11-15T22:30:00+08:00",
        wake_now=False,
    )
    assert (await send_revision(dm, evening))["applied"] == 1
    row = await dm.store.one("SELECT expires_at FROM automation_staging WHERE item_id='late'")
    assert row[0] == at("00:00", 16)
    assert (await dm.service.automation_bridge.status())["delegation"]["world_revision_plan"] == 1
    dm.time[0] = at("00:00", 16)
    assert (await dm.service.automation_bridge.status())["delegation"]["world_revision_plan"] == 0
    wake.assert_awaited_once()


@pytest.mark.parametrize("state", ["sleep", "nap", "disabled", "no_wake", "failed_wake"])
async def test_revision_wake_respects_rest_and_never_undoes_receipt(dm, monkeypatch, state):
    engine, fake, _ = await after_morning(dm)
    if state == "sleep":
        await engine.set_rest_policy(RestHoursConfig(rest_hours="12:00-14:00"))
    if state == "nap":
        dm.store.runtime.day_rest = (dm.clock() - 60, dm.clock() + 600)
    if state == "disabled":
        await engine.set_config({"enabled": False})
    wake = AsyncMock(side_effect=RuntimeError("signal unavailable"))
    monkeypatch.setattr(engine.planner, "request_replan", wake)
    entry = revision(wake_now=state != "no_wake")
    assert (await send_revision(dm, entry))["applied"] == 1
    assert (await send_revision(dm, entry))["skipped"] == 1
    assert wake.await_count == int(state == "failed_wake")
    assert [c[0] for c in fake.calls] == ["screen"]
    assert (
        await dm.store.one(
            "SELECT status FROM automation_inbox_receipts WHERE item_id=?", (entry["id"],)
        )
    )[0] == "applied"


async def test_revision_wakes_quiet_day_edits_only_public_pending_and_recovers(dm, monkeypatch):
    engine, fake, (move, cancel) = await after_morning(dm, "16:30", "17:00")
    editor = engine.planner
    export = await dm.service.automation_bridge.build_export_payload(now=dm.clock())
    assert {r["id"] for r in export["world_state"]["today_revision"]["today_agenda"]} == {
        move,
        cancel,
    }
    edits = [
        {"intent_id": move, "action": "move", "at_local_time": "19:30"},
        {"intent_id": cancel, "operation": "cancel"},
        {"intent_id": "fake", "action": "cancel"},
    ]
    entry = revision(
        plan=item(
            intents=[],
            agenda_changes=edits,
            ledger_posts=[{"key": "fruit", "summary": "晚上看看草莓"}],
        )["plan"]
    )
    assert (await send_revision(dm, entry))["applied"] == 1
    assert [r[0] for r in fake.calls] == ["screen"]
    fake.calls.clear()
    dm.time[0] += 14
    assert (await engine.trigger_plan_once(automatic=True))["status"] == "scheduled"
    dm.time[0] += 1
    with monkeypatch.context() as patch:
        patch.setattr(editor.journal, "commit", AsyncMock(side_effect=RuntimeError("power cut")))
        with pytest.raises(RuntimeError, match="power cut"):
            await engine.trigger_plan_once(automatic=True)
    row = await dm.store.one("SELECT * FROM life_plan_runs WHERE outcome='prepared'")
    assert row["trigger"] == "unchanged" and row["source"] == "automation_bridge"
    sealed = dm.store.vault.open("world-plan:" + row["id"], row["checkpoint"])
    assert sealed["_tainted_by_owner_memory"] is False
    assert [c["intent_id"] for c in sealed["agenda_changes"]] == [move, cancel]
    assert not (await dm.store.one("SELECT payload FROM automation_staging"))[0]
    reboot = LifeEngine(dm.service, clock=dm.clock)
    result = await reboot.trigger_plan_once(automatic=True)
    assert result["source"] == "automation_bridge" and result["planning_mode"] == "revision"
    assert result["intents_enqueued"] == 0
    moved = await dm.store.one("SELECT * FROM scheduled_intents WHERE id=?", (move,))
    assert (moved["status"], moved["execute_after"], moved["expire_at"]) == (
        "pending",
        at("19:30"),
        at("20:30"),
    )
    assert (await dm.store.one("SELECT status FROM scheduled_intents WHERE id=?", (cancel,)))[
        0
    ] == "gated_skip"
    run = await dm.store.one("SELECT * FROM life_plan_runs WHERE id=?", (row["id"],))
    assert run["avoided"] and run["outcome"] == "agenda_revised" and run["accepted"] == 2
    assert json.loads(run["reasons"]) == {
        "agenda_item_unavailable": 1,
        "agenda_moved": 1,
        "agenda_cancelled": 1,
    }
    events = await dm.service.event_ledger.read(now=dm.clock(), event_type="self_memo")
    assert len(events) == 1 and "revision:2026-11-15:fruit" in events[0].dedupe_key
    assert not fake.calls
    assert (await send_revision(dm, entry))["skipped"] == 1 and not fake.calls


async def test_revision_checkpoint_cannot_survive_into_tomorrows_morning(dm, monkeypatch):
    engine, fake, _ = await after_morning(dm)
    plan = item(
        current_module="idle",
        rest_minutes=20,
        intents=[],
        ledger_posts=[{"key": "old", "summary": "昨天的提醒"}],
    )["plan"]
    assert (await send_revision(dm, revision(plan=plan)))["applied"] == 1
    fake.calls.clear()
    dm.time[0] += 15
    monkeypatch.setattr(
        engine.planner.journal, "commit", AsyncMock(side_effect=RuntimeError("power cut"))
    )
    with pytest.raises(RuntimeError, match="power cut"):
        await engine.trigger_plan_once(automatic=True)
    assert not fake.calls
    dm.time[0] = at("07:31", day=16)
    reboot = LifeEngine(dm.service, clock=dm.clock)
    result = await reboot.trigger_plan_once(automatic=True)
    assert result["planning_mode"] == "morning" and result["source"] == "llm"
    assert len(fake.calls) == 1 and not dm.store.runtime.day_rest_end(dm.clock())
    row = await dm.store.one("SELECT * FROM life_plan_runs WHERE source='automation_bridge'")
    assert row["checkpoint"] is None and row["outcome"] == "interrupted"
    assert json.loads(row["reasons"]) == {"automation_revision_expired": 1}
    assert not await dm.service.event_ledger.read(now=dm.clock(), event_type="self_memo")


async def test_revision_action_filter_and_protected_items_cannot_be_edited(dm):
    engine, fake, _ = await after_morning(dm)
    hidden = await protected_items(dm)
    edits = [
        {"intent_id": key, "action": "move", "at_local_time": "20:30"}
        if i % 2
        else {"intent_id": key, "action": "cancel"}
        for i, key in enumerate(hidden)
    ]
    new = revision(
        plan=item(
            intents=[
                intent(at_local_time="16:15"),
                intent(at_local_time="10:00"),
                intent(action_name="unknown.act"),
            ],
            agenda_changes=edits,
        )["plan"]
    )
    assert (await send_revision(dm, new))["applied"] == 1
    fake.calls.clear()
    dm.time[0] += 15
    result = await engine.trigger_plan_once(automatic=True)
    assert result["source"] == "automation_bridge" and result["intents_enqueued"] == 1
    assert not fake.calls
    run = await dm.store.one(
        "SELECT * FROM life_plan_runs WHERE trigger!='morning' ORDER BY started DESC LIMIT 1"
    )
    assert json.loads(run["reasons"]) == {
        "agenda_item_unavailable": len(hidden),
        "window_expired": 1,
        "unknown_action": 1,
    }
    for key in hidden:
        assert tuple(
            await dm.store.one(
                "SELECT status,execute_after FROM scheduled_intents WHERE id=?", (key,)
            )
        ) == ("pending", at("18:00"))


async def test_revision_rechecks_owner_scope_inside_write_transaction(dm, monkeypatch):
    engine, fake, (key,) = await after_morning(dm, "17:00")
    edit = {"intent_id": key, "action": "cancel"}
    await send_revision(dm, revision(plan=item(intents=[], agenda_changes=[edit])["plan"]))
    commit = engine.planner.journal.commit

    async def switch_target(*args, **kwargs):
        async with dm.store.transaction():
            await dm.store.db.execute(
                "UPDATE scheduled_intents SET target_scope='owner:20000' WHERE id=?", (key,)
            )
        return await commit(*args, **kwargs)

    monkeypatch.setattr(engine.planner.journal, "commit", switch_target)
    dm.time[0] += 15
    assert (await engine.trigger_plan_once(automatic=True))["source"] == "automation_bridge"
    assert (await dm.store.one("SELECT status FROM scheduled_intents WHERE id=?", (key,)))[
        0
    ] == "pending"
    run = await dm.store.one("SELECT reasons FROM life_plan_runs WHERE source='automation_bridge'")
    assert json.loads(run[0]) == {"agenda_item_unavailable": 1}
    assert [c[0] for c in fake.calls] == ["screen"]


@pytest.mark.parametrize("choice", ["edit", "nap"])
async def test_revision_without_new_actions_or_funding_can_still_apply(dm, monkeypatch, choice):
    engine, fake, (key,) = await after_morning(dm, "16:30")
    plan = item(current_module="idle", intents=[])["plan"]
    if choice == "edit":
        plan["agenda_changes"] = [{"intent_id": key, "action": "cancel"}]
    else:
        plan["rest_minutes"] = 20
    await send_revision(dm, revision(plan=plan))
    monkeypatch.setattr(engine.catalog, "view", lambda *a, **kw: [])
    monkeypatch.setattr("hakimi.life_engine.paid_lane_available", lambda *a: False)
    dm.time[0] += 15
    result = await engine.trigger_plan_once(automatic=True)
    assert result["source"] == "automation_bridge" and result["planning_mode"] == "revision"
    if choice == "edit":
        assert (await dm.store.one("SELECT status FROM scheduled_intents WHERE id=?", (key,)))[
            0
        ] == "gated_skip"
    else:
        assert dm.store.runtime.day_rest_end(dm.clock()) == dm.clock() + 1200
    assert [c[0] for c in fake.calls] == ["screen"]


@pytest.mark.parametrize(
    "reason",
    ["missing", "expired", "broken", "disabled", "invalid", "private", "window", "bad_rest"],
)
async def test_revision_miss_or_unusable_falls_back_once(dm, reason):
    engine, fake, (key,) = await after_morning(dm, "16:45")
    if reason != "missing":
        plan = item(intents=[intent(at_local_time="18:30")])["plan"]
        if reason == "invalid":
            plan["intents"] = [intent(action_name="gone.play")]
        if reason in {"private", "window"}:
            if reason == "private":
                key = await add_agenda(dm, target_scope="owner:20000")
            plan.update(
                intents=[],
                agenda_changes=[
                    {
                        "intent_id": key,
                        "action": "move",
                        "at_local_time": "13:45" if reason == "private" else "23:59",
                    }
                ],
            )
        if reason == "bad_rest":
            plan.update(intents=[], rest_minutes=30)
        assert (await send_revision(dm, revision(plan=plan, ttl_hours=1)))["applied"] == 1
        if reason == "expired":
            dm.time[0] += 3600
        if reason == "disabled":
            dm.s.automation_bridge_enabled = False
        if reason == "broken":
            async with dm.store.transaction():
                await dm.store.db.execute("UPDATE automation_staging SET payload=x'00'")
    fake.calls.clear()
    fake.plan_json = json.dumps(item(intents=[])["plan"])
    dm.time[0] += 15
    result = await engine.trigger_plan_once()
    assert result["source"] == "llm" and result["planning_mode"] == "revision"
    assert (
        len(fake.calls) == 1
        and fake.calls[0][3]["life_plan"]
        and fake.calls[0][3]["morning_thinking"] is None
    )
    assert (await engine.trigger_plan_once(automatic=True))["status"] == "scheduled"
    assert (await dm.store.one("SELECT status FROM scheduled_intents WHERE id=?", (key,)))[
        0
    ] == "pending"
    row = await dm.store.one("SELECT reasons FROM life_plan_runs WHERE trigger='manual'")
    assert ("automation_plan_unusable" in json.loads(row[0])) == (
        reason in {"invalid", "private", "window", "bad_rest"}
    )


async def test_revision_slot_order_and_no_replay_across_replacements(dm):
    engine, fake, _ = await after_morning(dm)
    entries = [
        revision(id=s, slot=s, plan=item(intents=[intent(at_local_time=t)])["plan"], wake_now=False)
        for s, t in (("evening", "20:00"), ("midday", "17:00"), ("afternoon", "16:00"))
    ]
    assert (await send_revision(dm, *entries))["applied"] == 3
    newer = revision(id="updated", wake_now=False)
    assert (await send_revision(dm, newer))["applied"] == 1
    fake.calls.clear()
    for clock in ("17:30", "17:00", "20:00"):
        dm.time[0] += 60
        result = await engine.trigger_plan_once()
        assert result["source"] == "automation_bridge"
        row = await dm.store.one(
            "SELECT execute_after FROM scheduled_intents WHERE id=?", (result["intent_ids"][0],)
        )
        assert row[0] == at(clock)
    assert not fake.calls
    assert (await send_revision(dm, revision(id="consumed")))["skipped"] == 1
    assert (await dm.service.automation_bridge.status())["delegation"]["world_revision_plan"] == 0


async def start_active_mc(dm, engine, review):
    config = {"planner_min_minutes": 480, "planner_max_minutes": 480}
    if review is not None:
        config["active_session_review_minutes"] = review
    await engine.set_config(config)
    mc = dm.service.modules.get("minecraft")
    mc.node_online = lambda: True
    mc.remote_dispatcher = AsyncMock(side_effect=AssertionError("planning cannot dispatch MC"))
    mc.apply_status({"bridge_ready": True, "snapshot": {"connected": True}})
    await dm.service.world_state.update_state(
        current_module="minecraft", focus_level="MEDIUM", mood="curious"
    )
    return mc


@pytest.mark.parametrize(
    ("review", "override", "due", "seconds"),
    [
        (None, None, None, 90 * 60),
        (480, None, None, 480 * 60),
        (720, None, None, 480 * 60),
        (30, None, None, 30 * 60),
        (480, 150, None, 150),
        (480, None, 1200, 1200),
    ],
)
async def test_active_minecraft_review_limit_and_earlier_signals(
    dm, monkeypatch, review, override, due, seconds
):
    engine, fake, _ = await after_morning(dm)
    mc = await start_active_mc(dm, engine, review)
    if override is not None:
        monkeypatch.setattr("hakimi.life_engine.ACTIVE_SESSION_REVIEW_SECONDS", override)
    if due is not None:
        await dm.service.event_ledger.post(
            "farm", "crop_ready", "收菜", now=dm.clock(), due_at=dm.clock() + due
        )
    exported = await dm.service.automation_bridge.build_export_payload(now=dm.clock())
    state = exported["world_state"]["today_revision"]["current_state"]
    assert state["current_module"] == "minecraft" and state["mood"] == "curious"
    assert state["active_session_exit_action"] == "mc.disconnect"
    assert not fake.calls
    fake.plan_json = json.dumps(item(current_module="minecraft", intents=[])["plan"])
    result = await engine.trigger_plan_once()
    assert result["next_plan_at"] == dm.clock() + seconds
    assert len(fake.calls) == 1
    if seconds > 90 * 60:
        dm.time[0] += 90 * 60
        assert (await engine.trigger_plan_once(automatic=True))["status"] == "scheduled"
        assert len(fake.calls) == 1
    mc.remote_dispatcher.assert_not_called()


async def test_revision_wakes_eight_hour_mc_session_and_resumes_long_review(dm):
    engine, fake, (started, done, move) = await after_morning(dm, "13:15", "13:30", "17:00")
    mc = await start_active_mc(dm, engine, 480)
    fake.plan_json = json.dumps(item(current_module="minecraft", intents=[])["plan"])
    assert (await engine.trigger_plan_once())["next_plan_at"] == at("21:00")
    fake.calls.clear()
    dm.time[0] = at("14:00")
    await dm.service.world_state.mark_intent(done, "done", now=dm.clock())
    edits = [
        {"intent_id": started, "action": "cancel"},
        {"intent_id": done, "action": "cancel"},
        {"intent_id": move, "action": "move", "at_local_time": "18:30"},
        {"intent_id": move, "action": "cancel"},
    ]
    plan = item(current_module="minecraft", intents=[], agenda_changes=edits)["plan"]
    entry = revision(created_at="2026-11-15T14:00:00+08:00", plan=plan)
    assert (await send_revision(dm, entry))["applied"] == 1
    assert engine.planner.next_plan_at == dm.clock() + 15
    dm.time[0] += 15
    applied = await engine.trigger_plan_once(automatic=True)
    assert applied["source"] == "automation_bridge"
    assert applied["next_plan_at"] == dm.clock() + 480 * 60
    assert [call[0] for call in fake.calls] == ["screen"]
    rows = await dm.store.all("SELECT id,status,execute_after FROM scheduled_intents")
    assert {r["id"]: (r["status"], r["execute_after"]) for r in rows} == {
        started: ("pending", at("13:15")),
        done: ("done", at("13:30")),
        move: ("pending", at("18:30")),
    }
    record = await dm.store.one(
        "SELECT reasons FROM life_plan_runs WHERE source='automation_bridge'"
    )
    assert json.loads(record[0]) == {"agenda_item_unavailable": 3, "agenda_moved": 1}
    assert dm.service.world_state.current.current_module == "minecraft"
    mc.remote_dispatcher.assert_not_called()
