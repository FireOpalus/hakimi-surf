"""The offload queue shares the existing vault, receipts, backup and migration boundary."""

import gzip
import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from hakimi import bili_automation
from hakimi.automation_bridge import SCHEMA, AutomationBridge
from hakimi.db_backup import DatabaseBackup, decrypt_backup_bytes, verify_encrypted_backup
from hakimi.security import Rejected
from hakimi.sqlite_ddl import exec_ddl_statements
from hakimi.store import Store
from tests.fakes import FakeGateway
from tests.test_automation_dreams import chapter


@pytest.mark.sqlite_durable
async def test_offload_upgrades_existing_bridge_and_restores_sealed_staging(
    settings, store, tmp_path
):
    settings.automation_bridge_enabled = True
    settings.bili_patrol_delegate_to_automation = True
    now = datetime.fromisoformat("2026-12-29T22:00:00+08:00").timestamp()
    old = (
        "INSERT INTO automation_inbox_receipts VALUES "
        "('legacy','world_morning_seed','applied','old',1,'')"
    )
    async with store.transaction():
        await exec_ddl_statements(store.db, SCHEMA)
        await store.db.execute(old)
    assert not await store.one("SELECT 1 FROM sqlite_master WHERE name='automation_staging'")
    svc = SimpleNamespace(
        s=settings, store=store, ai=FakeGateway(), proactive=SimpleNamespace(scope="s")
    )
    bridge = AutomationBridge(svc)
    await bili_automation.exchange(
        bridge,
        [{"bvid": bv, "title": "公开片名测试"} for bv in ("BV1xx411c7mD", "BV1xx411c7mE")],
        now - 90,
    )
    body = "测试条目，只有正确的身份能打开。"
    created = "2026-12-29T21:59:00+08:00"
    payload = {
        "schema_version": 1,
        "items": [
            {
                "kind": "owner_digest",
                "id": "new",
                "day": "2026-12-29",
                "created_at": created,
                "body": body,
            },
            chapter(day="2026-12-29", created_at=created),
            {
                "kind": "world_morning_plan",
                "id": "agenda",
                "day": "2026-12-30",
                "created_at": created,
                "plan": {
                    "current_module": "idle",
                    "focus_level": "LOW",
                    "mood": "calm",
                    "rest_minutes": 20,
                },
            },
            {
                "kind": "bili_watch_result",
                "id": "bv",
                "day": "2026-12-29",
                "created_at": created,
                "bvid": "BV1xx411c7mD",
                "decision": "needs_native_video",
            },
        ],
    }
    assert (await bridge.ingest_payload(payload, now=now))["applied"] == 4
    assert (await bridge.list_receipts())["total"] == 5
    backup = DatabaseBackup(settings, store)
    _, raw = backup._create_local_backup("2026-12-29", date(2026, 12, 22))
    key = settings.encryption_key.get_secret_value()
    assert verify_encrypted_backup(next(backup.backup_dir.iterdir()), key)["ok"]
    snapshot = gzip.decompress(decrypt_backup_bytes(raw, key))
    assert body.encode() not in snapshot
    assert "公开片名测试".encode() not in snapshot and chapter()["title"].encode() not in snapshot
    restored_settings = settings.model_copy(update={"data_dir": tmp_path / "restore"})
    restored_settings.data_dir.mkdir()
    (restored_settings.data_dir / "hakimi.sqlite3").write_bytes(snapshot)
    restored = Store(restored_settings)
    await restored.open()
    try:
        svc.s, svc.store = restored_settings, restored
        other = AutomationBridge(svc)
        await other.initialize()
        async with restored.lock:
            assert (
                await other.pending_tx("owner_digest", "2026-12-29", now, binding="other") is None
            )
            assert (
                await other.pending_tx("owner_digest", "2026-12-29", now, binding="s")
            ).body == body
            dream = await other.pending_tx("dream_chapter", "2026-12-29", now, slot="sleep:first")
            assert dream.title == chapter()["title"]
            plan = await other.pending_tx("world_morning_plan", "2026-12-30", now)
            assert plan.plan.rest_minutes == 20
        assert (await bili_automation.pending(other, now))[0]["bvid"] == "BV1xx411c7mE"
        assert (await bili_automation.exchange(other, None, now))["native"] == ["BV1xx411c7mD"]
        assert (await other.ingest_payload(json.dumps(payload), now=now))["skipped"] == 4
        assert len(svc.ai.calls) == 4
    finally:
        await restored.close()


async def test_invalid_unicode_rejects_entire_batch_before_screen(settings, store):
    settings.automation_bridge_enabled = True
    svc = SimpleNamespace(s=settings, store=store, ai=FakeGateway())
    bridge = AutomationBridge(svc)
    item = {
        "kind": "owner_digest",
        "id": "fresh",
        "day": "2026-12-29",
        "created_at": "2026-12-29T21:59:00+08:00",
        "body": "这是一份小报。",
    }
    with pytest.raises(Rejected, match="automation_inbox_invalid"):
        await bridge.ingest_payload(
            json.dumps({"schema_version": 1, "items": [item, dict(item, id="bad", body="\ud800")]}),
            now=datetime.fromisoformat(item["created_at"]).timestamp(),
        )
    assert not svc.ai.calls and (await bridge.list_receipts())["total"] == 0
