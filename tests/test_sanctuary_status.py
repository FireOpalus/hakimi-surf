"""Status reflects live signals and public records, not plans, titles or dormant caches."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from hakimi import outgoing
from hakimi.companion_protocol import Status
from hakimi.dreams.types import DAY, ZONE, DreamSettings
from hakimi.models import Message
from hakimi.plugin_bus import RemoteModuleProxy
from hakimi.sanctuary import PREFIX
from plugins.minecraft.play_brain import McBrainConfig
from tests.helpers.mc_play_brain import (
    connect_mc_plugin_on_bus,
    connected_snapshot,
    make_mc_node_transport,
    wait_until,
)
from tests.test_dreams import NIGHT
from tests.test_dreams_sharing import GOOD
from tests.test_sanctuary import AUTH, Pair
from tests.test_sanctuary import pair as pair

NOON = NIGHT - 11 * 3600
PRIVATE = "SENTINEL-private-sign-and-players"


async def view(api: Pair) -> Status:
    r = await api[1].get(PREFIX + "/status", headers=AUTH)
    assert r.status_code == 200 and PRIVATE not in r.text
    data = Status.model_validate_json(r.content)
    assert any("\u4e00" <= c <= "\u9fff" for c in data.status_line)
    return data


async def test_real_vitals_mood_whitelist_and_absent_world(pair: Pair) -> None:
    svc, _ = pair
    world = svc.world_state
    world.clock = lambda: NOON
    await world.update_state(energy=18.5, mood="creative")
    state = await view(pair)
    assert state.energy == 18.5 and state.mood == "creative"
    assert state.rhythm == "bedtime_drowsy" and state.activity == "idle"
    assert state.rest == "awake" and not state.sleeping and not state.dreaming
    assert state.social_battery is not None and state.warmth is None
    assert state.mc.today_minutes is None and state.mc.deaths is None
    await world.update_state(mood=PRIVATE, current_module="placeholder", focus_level="MEDIUM")
    state = await view(pair)
    assert state.mood is None and state.activity == "busy"
    world.experience.ready = False
    missing = await view(pair)
    assert missing.activity == "unknown" and missing.rest is missing.rhythm is None
    assert missing.energy is missing.social_battery is missing.mood is None
    assert missing.sleeping is missing.dreaming is None


async def test_sleep_nap_actual_draw_and_expiry_without_reading_dream_text(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = pair
    now = NIGHT
    svc.world_state.clock = lambda: now
    journal = svc.dreams.journal
    window = svc.dreams.window(now)
    assert window
    sleeping = await view(pair)
    assert sleeping.activity == "sleeping" and sleeping.sleeping and not sleeping.dreaming
    async with svc.store.transaction():
        ident = await journal.insert_tx(window, GOOD, DreamSettings(), now)
    assert ident
    monkeypatch.setattr(journal, "_draft", Mock(side_effect=AssertionError("no private text")))
    dream = await view(pair)
    assert dream.dreaming and dream.sleeping and dream.activity == "dreaming"
    assert "dreams" not in dream.capabilities
    now += 300
    assert (await view(pair)).activity == "sleeping"
    now -= 301
    assert not (await view(pair)).dreaming
    now = NIGHT + 10
    await journal.delete(ident)
    assert not (await view(pair)).dreaming
    now = NOON + DAY
    svc.store.runtime.day_rest = (now - 60, now + 600)
    assert (await view(pair)).activity == "napping"
    now += 601
    assert not (await view(pair)).sleeping


async def test_mc_requires_real_fresh_status_and_heartbeat(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = pair
    now = NOON
    world = svc.world_state
    world.clock = lambda: now
    payload: dict[str, Any] = {
        "connected": True,
        "bridge_ready": True,
        "updated_at": now,
        "brain": {"progression_stage": "diamond", "session_intent": PRIVATE},
        "nearby_players": [PRIVATE],
        "recent_chat_or_sign": PRIVATE,
        "pos": [1, 2, 3],
        "deaths": 99,
        "hours": 42,
        "activity": PRIVATE,
    }
    mc = SimpleNamespace(inactive_reason=None, attention_level="HIGH", status_dict=lambda: payload)
    monkeypatch.setitem(svc.modules._modules, "minecraft", mc)
    assert (await view(pair)).mc.online is not True
    await world.experience.mc_snapshot("mine", now)
    state = await view(pair)
    assert state.mc.online and state.activity == "minecraft" and state.mc.stage == "diamond"
    assert state.mc.deaths is state.mc.today_minutes is None
    payload["brain"]["progression_stage"] = PRIVATE
    assert (await view(pair)).mc.stage is None
    payload["updated_at"] = now + 5
    assert (await view(pair)).mc.online is not True
    payload["updated_at"] = now
    now += 40
    state = await view(pair)
    assert not state.mc.online and state.activity != "minecraft" and state.mc.stage is None
    payload.update(updated_at=now, connected=False)
    await world.experience.mc_snapshot("mine", now)
    state = await view(pair)
    assert state.mc.online is False and state.activity != "minecraft"
    payload.update(connected=True)
    await world.experience.mc_snapshot("", now, disconnected=True)
    assert (await view(pair)).activity != "minecraft"


async def test_plugin_snapshot_to_house_via_real_bus_and_world_heartbeat(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = pair
    now = NOON
    svc.world_state.clock = svc.plugin_bus.clock = lambda: now
    svc.modules.unregister("minecraft")
    monkeypatch.setattr(svc, "node_transport", make_mc_node_transport())
    async with connect_mc_plugin_on_bus(
        svc.plugin_bus, clock=lambda: now, brain_config=McBrainConfig(pure_virtual_clock=True)
    ) as (plugin, _):
        proxy = svc.modules.get("minecraft")
        assert isinstance(proxy, RemoteModuleProxy)
        await wait_until(lambda: proxy.status_dict().get("bridge_ready") is True)
        assert (await view(pair)).mc.online is False
        plugin.session_intent = PRIVATE
        await svc.plugin_bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    recent_chat_or_sign=PRIVATE,
                    active_task="mine",
                    updated_at=now,
                    equipment={"main_hand": "diamond_pickaxe"},
                    inventory_summary=["diamond_pickaxe:1"],
                ),
            }
        )
        await wait_until(lambda: proxy.status_dict().get("connected") is True)
        await wait_until(lambda: svc.world_state.current.current_module == "minecraft")
        assert proxy.status_dict()["recent_chat_or_sign"] == PRIVATE
        live = await view(pair)
        assert live.activity == "minecraft" and live.mc.online is True
        assert live.mc.stage == "diamond" and live.mc.deaths is None
        now += 41
        stale = await view(pair)
        assert stale.activity != "minecraft" and stale.mc.online is stale.mc.stage is None


async def test_highlights_recheck_visibility_no_history_as_presence(pair: Pair) -> None:
    svc, client = pair
    world = svc.world_state
    world.clock = lambda: NOON
    day = datetime.fromtimestamp(NOON, ZONE).date().isoformat()
    recap = {
        "daily_total_minutes": 51,
        "recap_date": day,
        "progression_stage": "iron",
        "patrol_summary": PRIVATE,
        "chat": PRIVATE,
        "deaths": 9,
    }

    async def record(kind: str, data: dict[str, Any], at: float = NOON) -> None:
        async with svc.store.transaction():
            await world.insert_event_tx(world.make_event("minecraft", kind, data, now=at))

    for flag in ("private_first", "owner_private", "tainted_by_owner", "audience"):
        await record("mc_session_recap", {**recap, flag: True})
    await record("mc_rare_find", {"visibility": "owner_private"})
    await record("mc_progression_milestone", {"stage": "diamond"}, NOON - 8 * DAY)
    await record("mc_rare_find", {"summary": PRIVATE}, NOON + 1)
    state = await view(pair)
    assert state.mc.last_public_stage is state.mc.today_minutes is state.mc.highlight is None
    await record("mc_session_recap", recap)
    await record("mc_session_recap", {**recap, "daily_total_minutes": True})
    await record(
        "mc_session_recap", {**recap, "recap_date": "2000-01-01", "daily_total_minutes": 12}
    )
    state = await view(pair)
    assert state.mc.last_public_stage == "iron" and state.mc.today_minutes == 51
    assert not state.mc.online and state.mc.stage is None and state.activity != "minecraft"
    assert state.mc.deaths is None
    await record("mc_progression_milestone", {"stage": "diamond", "summary": PRIVATE})
    state = await view(pair)
    assert state.mc.highlight == "progression" and state.mc.last_public_stage == "diamond"
    note = await client.get(PREFIX + "/keepsake", headers=AUTH)
    assert note.json()["kind"] == "adventure" and PRIVATE not in note.text
    world.public_event_filter = lambda *_: False
    state = await view(pair)
    assert state.mc.last_public_stage is state.mc.today_minutes is state.mc.highlight is None
    note = await client.get(PREFIX + "/keepsake", headers=AUTH)
    assert note.json()["kind"] == "company" and PRIVATE not in note.text


async def test_patrol_learning_chat_voice_and_lamp_priority(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = pair
    world = svc.world_state
    world.clock = lambda: NOON
    exp = world.experience
    svc.s.sanctuary_warmth = True
    assert (await view(pair)).activity == "warmth"
    await exp.bili_reading(True, NOON)
    assert (await view(pair)).activity == "studying"
    patrol = SimpleNamespace(
        inactive_reason=None, current_activity=AsyncMock(return_value="bili_patrol")
    )
    monkeypatch.setitem(svc.modules._modules, "bilibili_surf", patrol)
    assert (await view(pair)).activity == "bili_patrol"
    async with exp.chatting():
        assert (await view(pair)).activity == "chatting"
        with monkeypatch.context() as patch:
            peer = SimpleNamespace(
                session=SimpleNamespace(id=PRIVATE, game_title=PRIVATE, finalized=False),
                ready=asyncio.Event(),
                closed=False,
            )
            patch.setattr(svc.voice_companion, "_peer", peer)
            assert (await view(pair)).activity == "chatting"
            peer.ready.set()
            assert (await view(pair)).activity == "voice"
            peer.session.finalized = True
            assert (await view(pair)).activity == "chatting"
    patrol.current_activity.return_value = PRIVATE
    await exp.bili_reading(False, NOON)
    assert (await view(pair)).activity == "warmth"
    async with svc.store.transaction():
        await svc.store.db.execute(
            "INSERT INTO colab_jobs(id,job_type,status,payload,created_at,updated_at,day)"
            " VALUES('offline','rvc_cover','queued',x'00',?,?,'2027-04-03')",
            (NOON, NOON),
        )
    assert (await view(pair)).activity == "warmth"
    async with svc.store.transaction():
        await svc.store.db.execute(
            "UPDATE colab_jobs SET status='running',started_at=? WHERE id='offline'", (NOON,)
        )
    assert (await view(pair)).activity == "studying"
    world.clock = lambda: NOON + 7201
    assert (await view(pair)).activity == "warmth"


@pytest.mark.parametrize("song", [True, False])
async def test_audio_activity_is_real_send_scoped_and_cancellation_safe(
    pair: Pair, song: bool, message: Message, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = pair
    svc.world_state.clock = lambda: NOON
    client = Mock()
    client.can_send_now.return_value = (True, "")
    monkeypatch.setattr(outgoing, "service_voice_reply", lambda _: client)
    monkeypatch.setattr(outgoing, "_resolve_platform_voice_capability", lambda *_: (True, "mp3"))
    started = asyncio.Event()

    async def blocked(*args: Any, **kwargs: Any) -> None:
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(outgoing, "_dispatch_platform_audio", blocked)
    task = asyncio.create_task(
        outgoing._deliver_audio_or_fallback(
            svc,
            message,
            is_song=song,
            delay_before=False,
            delay_seconds=0,
            anchor={},
            include_anchor=False,
            targets=[],
            valid=AsyncMock(return_value=True),
            acknowledge=AsyncMock(),
            before_dispatch=None,
            proactive=False,
            explicit_voice=True,
            apply_output=False,
            load_audio=AsyncMock(
                return_value=(b"data", "mp3", "audio/mpeg", 1000, PRIVATE, PRIVATE)
            ),
            fallback_text=PRIVATE,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert (await view(pair)).activity == ("singing" if song else "voice")
        with svc.world_state.experience.audio_delivery(is_song=not song):
            assert (await view(pair)).activity == "singing"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (await view(pair)).activity == "idle"


async def test_live_audio_blocks_both_quiet_draw_and_waking_hint(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = pair
    engine = svc.dreams
    policy = DreamSettings(night_probability=1.0)
    await engine.journal.save(policy, 0, NIGHT)
    window = engine.window(NIGHT)
    assert window
    assert not await engine.tick(NIGHT - 1200)
    with svc.world_state.experience.audio_delivery(is_song=True):
        assert not await engine.tick(NIGHT)
    assert not await engine.tick(NIGHT + 60)
    assert await engine.tick(NIGHT + 1260)
    monkeypatch.setattr(svc.voice_companion, "has_live_session", lambda: True)
    assert not await engine.inspiration(window.end + 5)
