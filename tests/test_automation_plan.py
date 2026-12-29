"""Public morning delegation through the same calendar, catalog, journal and gatekeeper."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from hakimi.life_engine import LifeEngine, LifeEngineConfig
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
