"""Real SQLite, real world tables, no external services or worker loops."""

from __future__ import annotations

import asyncio
import gzip
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.config import Settings
from hakimi.db_backup import DatabaseBackup, decrypt_backup_bytes
from hakimi.dreams.composer import MOTIFS, STORIES, WORLDS, compose, preview
from hakimi.dreams.engine import DreamEngine
from hakimi.dreams.journal import Journal
from hakimi.dreams.types import DAY, ZONE, Browse, Draft, DreamSettings, Image, Preview, Window
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.store import Store
from tests.fakes import FakeGateway
from tests.test_admin import TOKEN

NIGHT = datetime(2027, 4, 3, 23, 30, tzinfo=ZONE).timestamp()
WAKE = NIGHT + 8.5 * 3600


@asynccontextmanager
async def dream_app(settings: Settings) -> AsyncIterator[FastAPI]:
    s = settings.model_copy(update={"rest_hours_enabled": True, "admin_token": SecretStr(TOKEN)})
    app = create_app(s, gateway_factory=FakeGateway, start_workers=False)
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture(autouse=True)
def guarantee_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    """These preexisting clock and concurrency tests exercise a successful draw."""
    monkeypatch.setattr("hakimi.dreams.engine.draw_slot", lambda slot, policy: True)


@pytest.fixture
async def svc(settings: Settings) -> AsyncIterator[Service]:
    async with dream_app(settings) as app:
        yield app.state.service


async def seed(
    journal: Journal,
    now: float,
    key: str = "night",
    draft: Draft | None = None,
    policy: DreamSettings | None = None,
) -> str:
    async with journal.store.transaction():
        entry = await journal.insert_tx(
            Window(key, "sleep", now - 1200, now + 3600),
            draft or compose(key),
            policy or DreamSettings(),
            now,
        )
        assert entry
        return entry


def test_catalog_coverage_diverse_local_copy_and_preview() -> None:
    for world in WORLDS:
        for style in STORIES:
            options = Preview(world=world, style=style, motif="雪花", seed=31)
            draft = preview(options)
            assert draft == preview(options)
            assert (draft.world, draft.style) == (world, style)
            assert 100 <= len(draft.body) <= 260
            assert draft.images[0].motif == "雪花"
            assert all(i.origin == "builtin" and i.motif in draft.body for i in draft.images)
    recent: list[Draft] = []
    for seed_value in range(120):
        draft = compose(seed_value, [Image(motif=m) for m in MOTIFS], recent)
        assert draft.style not in {d.style for d in recent[:6]}
        assert draft.world not in {d.world for d in recent[:7]}
        assert not {i.motif for i in draft.images} & {i.motif for d in recent[:4] for i in d.images}
        recent.insert(0, draft)
    assert len({d.body for d in recent}) == len(recent)
    recent.clear()
    for n in range(80):
        draft = compose(n, [Image(motif="星星", origin="zone0")], recent)
        assert draft.title not in {d.title for d in recent[:8]}
        assert not {i.motif for i in draft.images} & {i.motif for d in recent[:4] for i in d.images}
        recent.insert(0, draft)
    with pytest.raises(ValueError):
        preview(Preview(motif="随意的外部文本"))


async def test_window_crosses_midnight_concurrent_ticks_restart_and_delete(svc: Service) -> None:
    engine = svc.dreams
    window = engine.window(NIGHT)
    assert window and window.key == engine.window(NIGHT + 3600).key
    assert window.end == pytest.approx(WAKE, abs=0.01)
    assert engine.window(WAKE) is None
    assert await engine.tick(NIGHT) is None
    assert await engine.tick(NIGHT + 1199) is None
    entries = await asyncio.gather(*(engine.tick(NIGHT + 1200) for _ in range(4)))
    assert sum(bool(x) for x in entries) == 1
    entry = next(x for x in entries if x)
    assert not svc.ai.calls
    assert not await svc.store.one("SELECT 1 FROM ledger")
    assert not await svc.store.one("SELECT 1 FROM dream_passes")
    assert not await svc.store.one("SELECT 1 FROM roaming_events")
    assert not await svc.store.one("SELECT 1 FROM memory")
    assert not await svc.store.one("SELECT 1 FROM event_ledger")
    resumed = DreamEngine(svc)
    await resumed.journal.initialize()
    assert await resumed.tick(NIGHT + 3600) is None
    await resumed.journal.delete(entry)
    assert await resumed.tick(NIGHT + 7200) is None
    assert await resumed.journal.occupied_tx(window.key)
    assert not await svc.store.one("SELECT 1 FROM dream_entries WHERE id IS NOT NULL")
    assert not await resumed.inspiration(WAKE)


async def test_real_nap_duration_enabled_and_disabled(svc: Service) -> None:
    start = NIGHT - 10 * 3600 + 0.13
    engine = svc.dreams
    assert engine.window(start) is None
    await svc.store.db.execute(
        "UPDATE world_day_rest SET started=?,ends=? WHERE id=1", (start, start + 1800)
    )
    await svc.world_state.refresh()
    assert engine.window(start).kind == "day_rest"
    await engine.journal.save(DreamSettings(naps=False), 0, start)
    assert not await engine.tick(start)
    assert not await engine.tick(start + 400)
    await engine.journal.save(DreamSettings(), 1, start + 401)
    assert not await engine.tick(start + 401)
    assert not await engine.tick(start + 760)
    entry = await engine.tick(start + 762)
    assert entry
    assert (await engine.journal.detail(entry, start + 800))["rest_kind"] == "day_rest"
    assert not await engine.tick(start + 1300)
    assert engine.window(start + 1800) is None


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE world_social_battery SET active_turns=1",
        f"UPDATE world_social_battery SET last_reply_at={NIGHT + 950}",
        "UPDATE world_state SET focus_level='HIGH'",
        "UPDATE world_state SET current_module='minecraft'",
        "UPDATE world_rhythm SET mc_task='mining'",
        f"UPDATE world_rhythm SET mc_until={WAKE}",
        f"UPDATE world_rhythm SET bili_until={WAKE}",
        f"INSERT INTO jobs VALUES('j','s','u','message',NULL,'pending',{NIGHT},{WAKE})",
        f"INSERT INTO jobs VALUES('j','s','u','message',NULL,'done',{NIGHT + 1195},{WAKE})",
        f"INSERT INTO bili_patrol_runs VALUES('p','today','test','working',{NIGHT},NULL)",
        "INSERT INTO scheduled_intents(id,created_at,execute_after,expire_at,target_module,"
        f"action_type,status) VALUES('i',{NIGHT},{NIGHT},{WAKE},'minecraft','play','executing')",
        "DELETE FROM world_rhythm",
    ],
)
async def test_activity_or_missing_rhythm_blocks_sleep(svc: Service, sql: str) -> None:
    assert not await svc.dreams.tick(NIGHT)
    await svc.store.db.execute(sql)
    assert not await svc.dreams.tick(NIGHT + 1200)
    assert not await svc.store.one("SELECT 1 FROM dream_entries")


async def test_restart_requires_observed_quiet_and_final_recheck(
    svc: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = svc.dreams
    assert not await engine.tick(WAKE - 1400)
    assert not await DreamEngine(svc).tick(WAKE - 180)
    activity = AsyncMock(return_value="bili_patrol")
    monkeypatch.setattr(svc.modules.active()[0], "current_activity", activity)
    assert not await engine.tick(WAKE - 180)
    activity.return_value = None
    assert not await engine.tick(WAKE - 60)
    assert not await engine.tick(WAKE)
    assert not await engine.tick(NIGHT + DAY)

    async def interrupted(*, now: float) -> list[str]:
        assert not svc.store.lock.locked()
        await svc.store.db.execute("UPDATE world_social_battery SET active_turns=1")
        return ["灯塔"]

    monkeypatch.setattr(svc.memory_hub, "public_experience_summaries", interrupted)
    assert not await engine.tick(NIGHT + DAY + 1300)
    assert not await svc.store.one("SELECT 1 FROM dream_entries")


async def test_clarity_cooldown_pinning_expiry_and_ntp_rollback(store: Store) -> None:
    journal = Journal(store)
    await journal.initialize()
    entry = await seed(journal, NIGHT)
    assert (await journal.detail(entry, NIGHT - 30))["clarity"] == 1
    assert (await journal.detail(entry, NIGHT + 15 * DAY))["clarity"] == pytest.approx(0.5)
    await journal.favorite(entry, True, NIGHT + 15 * DAY)
    await journal.favorite(entry, True, NIGHT + 25 * DAY)
    await journal.prune(NIGHT + 50 * DAY)
    assert (await journal.detail(entry, NIGHT + 50 * DAY))["clarity"] == pytest.approx(0.5)
    await journal.favorite(entry, False, NIGHT + 50 * DAY)
    assert (await journal.detail(entry, NIGHT + 53 * DAY))["clarity"] == pytest.approx(0.4)
    await journal.rewarm(entry, NIGHT + 54 * DAY)
    late = NIGHT + 54 * DAY
    assert (await journal.detail(entry, late - 20))["cooldown_seconds"] == DAY
    assert (await journal.detail(entry, late - 20))["clarity"] == 1
    with pytest.raises(Rejected, match="dream_cooldown"):
        await journal.rewarm(entry, late + DAY - 1)
    await journal.rewarm(entry, late + DAY)
    expired = late + 31 * DAY
    assert not (await journal.browse(Browse(), expired))["items"]
    with pytest.raises(Rejected, match="dream_not_found"):
        await journal.favorite(entry, True, expired)
    await journal.prune(expired)
    assert await journal.occupied_tx("night")
    assert (await store.one("SELECT payload FROM dream_entries"))[0] is None


@pytest.mark.sqlite_durable
async def test_fernet_context_replay_migration_and_existing_backup(store: Store) -> None:
    journal = Journal(store)
    await journal.initialize()
    first = await seed(journal, NIGHT, "one")
    second = await seed(journal, NIGHT + DAY, "two")
    await journal.save(DreamSettings(naps=False), 0, NIGHT)
    await journal.initialize()
    assert (await journal.settings_tx())[0].naps is False
    day = date(2027, 4, 3)
    backup = DatabaseBackup(store.s, store)
    _, encrypted = await asyncio.to_thread(backup._create_local_backup, day.isoformat(), day)
    raw = gzip.decompress(
        decrypt_backup_bytes(encrypted, store.s.encryption_key.get_secret_value())
    )
    original = await journal.detail(first, NIGHT)
    assert original["body"].encode() not in raw
    assert b"retention_days" not in raw
    restore = sqlite3.connect(":memory:")
    try:
        restore.deserialize(raw)
        assert restore.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert restore.execute("SELECT COUNT(*) FROM dream_entries").fetchone()[0] == 2
        assert restore.execute("SELECT COUNT(*) FROM dream_passes").fetchone()[0] == 0
        assert restore.execute("SELECT COUNT(*) FROM dream_settings").fetchone()[0] == 1
    finally:
        restore.close()
    await store.db.execute(
        "UPDATE dream_entries SET payload=(SELECT payload FROM dream_entries WHERE id=?) "
        "WHERE id=?",
        (first, second),
    )
    assert (await journal.detail(second, NIGHT + DAY))["unavailable"]
    assert (await journal.detail(first, NIGHT)) == original
    await store.db.execute("UPDATE dream_settings SET revision=revision+1")
    with pytest.raises(Rejected, match="ciphertext_context_mismatch"):
        await journal.settings_tx()


@pytest.mark.sqlite_durable
async def test_restart_with_unaware_core_store_preserves_tombstone(settings: Settings) -> None:
    async with dream_app(settings) as app:
        engine = app.state.service.dreams
        await engine.journal.save(DreamSettings(naps=False), 0, NIGHT)
        await engine.tick(NIGHT)
        entry = await engine.tick(NIGHT + 1200)
        assert entry
        window = engine.window(NIGHT)
        assert window
        await engine.journal.delete(entry)
    # Store.open owns core migrations, without the optional module initializer.
    core = Store(settings)
    await core.open()
    try:
        assert (await core.one("PRAGMA integrity_check"))[0] == "ok"
        assert (await core.one("SELECT COUNT(*) FROM dream_entries"))[0] == 1
    finally:
        await core.close()
    async with dream_app(settings) as app:
        engine = app.state.service.dreams
        policy, revision = await engine.journal.settings_tx()
        assert revision == 1 and not policy.naps
        assert await engine.journal.occupied_tx(window.key)
        assert not await engine.tick(NIGHT + 3600)
        assert not await engine.tick(NIGHT + 5000)
        assert not (await engine.journal.browse(Browse(), NIGHT + 5000))["items"]


async def test_disable_during_collection_cancels_without_placeholder(
    svc: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = svc.dreams
    await engine.tick(NIGHT)

    async def disable(*, now: float) -> list[str]:
        await engine.journal.save(DreamSettings(enabled=False), 0, now)
        return ["下雪"]

    monkeypatch.setattr(svc.memory_hub, "public_experience_summaries", disable)
    assert not await engine.tick(NIGHT + 1200)
    assert not await svc.store.one("SELECT 1 FROM dream_entries")
    assert not await svc.store.one("SELECT 1 FROM dream_passes")
    assert not svc.ai.calls
