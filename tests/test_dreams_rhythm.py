"""Real quiet periods and missed draws, including process and calendar boundaries."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from hakimi.config import Settings
from hakimi.dreams.composer import compose
from hakimi.dreams.engine import DreamEngine
from hakimi.dreams.rhythm import Slot, current_slot, draw_slot, slots
from hakimi.dreams.types import DAY, DreamSettings, Window
from tests.test_dreams import NIGHT, WAKE, dream_app


def test_slot_envelope_downgrade_and_independent_draws() -> None:
    policy = DreamSettings()
    assert (policy.night_slots, policy.night_probability, policy.nap_probability) == (2, 0.78, 0.35)
    for bad in (
        {"night_slots": True},
        {"night_slots": 0},
        {"night_slots": 5},
        {"night_probability": 1.01},
        {"nap_probability": -0.001},
    ):
        with pytest.raises(ValidationError):
            DreamSettings.model_validate(bad)
    for hours, expected in ((9, 4), (5, 3), (3, 2), (1, 1), (0.25, 0)):
        w = Window("start", "sleep", 0, hours * 3600)
        times = slots(w, DreamSettings(night_slots=4))
        assert len(times) == expected
        for item in times:
            assert 0 <= item.start < item.stop <= w.end
            assert current_slot(w, DreamSettings(night_slots=4), item.start) == item
    night = [draw_slot(Slot(str(i), "first", 0, 1), policy) for i in range(1000)]
    nap = [draw_slot(Slot(f"nap{i}", "nap", 0, 1), policy) for i in range(1000)]
    assert 730 < sum(night) < 830
    assert 300 < sum(nap) < 400


async def test_concurrent_hits_misses_and_true_wake(settings: Settings) -> None:
    async with dream_app(settings) as app:
        svc = app.state.service
        engine = svc.dreams
        missed = DreamSettings(night_slots=4, night_probability=0.0, mode="assisted")
        await engine.journal.save(missed, 0, NIGHT)
        reads = AsyncMock(return_value=[])
        svc.memory_hub.public_experience_summaries = reads
        night = engine.window(NIGHT)
        first, mid, late, dawn = slots(night, missed)
        assert not await engine.tick(first.start)
        assert not any(await asyncio.gather(*(engine.tick(first.start + 1200) for _ in range(5))))
        reads.assert_not_called()
        assert await engine.journal.occupied_tx(first.key)
        assert not await svc.store.one("SELECT 1 FROM dream_entries WHERE payload IS NOT NULL")
        assert not svc.ai.calls
        # Changing policy, restarting and waiting again cannot re-roll a miss.
        hit = DreamSettings(night_slots=4, night_probability=1.0)
        await engine.journal.save(hit, 1, first.start + 1300)
        engine = DreamEngine(svc)
        assert not await engine.tick(first.start + 1400)
        assert not await engine.tick(first.start + 2700)
        assert not await engine.tick(mid.stop + 1)
        assert not await engine.tick(late.start)
        results = await asyncio.gather(*(engine.tick(late.start + 1200) for _ in range(6)))
        assert sum(bool(x) for x in results) == 1
        assert not await engine.tick(dawn.start)
        last = await engine.tick(dawn.start + 1200)
        assert last
        rows = await svc.store.all("SELECT * FROM dream_entries ORDER BY rowid")
        assert [r["window"] for r in rows] == [first.key, late.key, dawn.key]
        assert all(r["wake_at"] == WAKE for r in rows[1:])
        assert (await engine.journal.detail(last, WAKE))["stage"] == "dawn"
        await engine.tick(WAKE)
        active = await svc.store.all(
            "SELECT id FROM dream_entries WHERE afterglow_until>?", (WAKE,)
        )
        assert [r[0] for r in active] == [last]


async def test_pre_sleep_snapshot_survives_recovery_and_restart_skips_earlier_slots(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with dream_app(settings) as app:
        svc = app.state.service
        engine = svc.dreams
        policy = DreamSettings(night_slots=3, night_probability=1.0)
        await engine.journal.save(policy, 0, NIGHT)
        first, deep, dawn = slots(engine.window(NIGHT), policy)
        spy = Mock(wraps=compose)
        monkeypatch.setattr("hakimi.dreams.engine.compose", spy)
        await svc.store.db.execute("UPDATE world_state SET energy=15,mood='curious'")
        await svc.world_state.refresh()
        await engine.tick(first.start - 1)
        await svc.store.db.execute("UPDATE world_state SET energy=90,mood='sleeping'")
        await svc.world_state.refresh()
        await engine.tick(first.start)
        assert await engine.tick(first.start + 1200)
        assert spy.call_args.kwargs["energy"] == 15
        assert spy.call_args.kwargs["mood"] == "curious"
        restarted = DreamEngine(svc)
        assert not await restarted.tick(deep.stop - 50)
        assert not await restarted.tick(deep.stop + 1250)
        assert not await restarted.tick(dawn.start)
        assert await restarted.tick(dawn.start + 1200)
        assert not await restarted.journal.occupied_tx(deep.key)
        assert not await DreamEngine(svc).tick(WAKE + DAY)
        assert (await svc.store.one("SELECT COUNT(*) FROM dream_entries"))[0] == 2


async def test_dawn_does_not_move_when_config_adds_deep_slots(settings: Settings) -> None:
    async with dream_app(settings) as app:
        svc = app.state.service
        engine = svc.dreams
        night = engine.window(NIGHT)
        assert night
        policy = DreamSettings(night_probability=0.0)
        await engine.journal.save(policy, 0, NIGHT)
        dawn = slots(night, policy)[-1]
        await engine.tick(dawn.start)
        assert not await engine.tick(dawn.start + 1200)
        assert await engine.journal.occupied_tx(dawn.key)
        revised = DreamSettings(night_slots=4, night_probability=1.0)
        await engine.journal.save(revised, 1, dawn.start + 1201)
        assert slots(night, revised)[-1].key == dawn.key
        resumed = DreamEngine(svc)
        assert not await resumed.tick(dawn.start + 1250)
        assert not await resumed.tick(dawn.start + 2450)
        assert not await svc.store.one("SELECT 1 FROM dream_entries WHERE payload IS NOT NULL")
