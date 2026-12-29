"""The offload queue shares the existing vault, receipts, backup and migration boundary."""

import gzip
import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from hakimi.automation_bridge import SCHEMA, AutomationBridge
from hakimi.db_backup import DatabaseBackup, decrypt_backup_bytes, verify_encrypted_backup
from hakimi.sqlite_ddl import exec_ddl_statements
from hakimi.store import Store
from tests.fakes import FakeGateway


@pytest.mark.sqlite_durable
async def test_offload_upgrades_existing_bridge_and_restores_sealed_staging(
    settings, store, tmp_path
):
    settings.automation_bridge_enabled = True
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
    body = "测试条目，只有正确的身份能打开。"
    payload = {
        "schema_version": 1,
        "items": [
            {
                "kind": "owner_digest",
                "id": "new",
                "day": "2026-12-29",
                "created_at": "2026-12-29T21:59:00+08:00",
                "body": body,
            }
        ],
    }
    assert (await bridge.ingest_payload(payload, now=now))["applied"] == 1
    assert (await bridge.list_receipts())["total"] == 2
    backup = DatabaseBackup(settings, store)
    _, raw = backup._create_local_backup("2026-12-29", date(2026, 12, 22))
    key = settings.encryption_key.get_secret_value()
    assert verify_encrypted_backup(next(backup.backup_dir.iterdir()), key)["ok"]
    snapshot = gzip.decompress(decrypt_backup_bytes(raw, key))
    assert body.encode() not in snapshot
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
        assert (await other.ingest_payload(json.dumps(payload), now=now))["skipped"] == 1
        assert len(svc.ai.calls) == 1
    finally:
        await restored.close()
