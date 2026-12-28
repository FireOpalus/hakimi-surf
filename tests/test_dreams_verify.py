"""Verify the live candidate projection without returning source text, keys or proofs."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, Mock

import pytest

from hakimi.dreams.composer import compose, preview
from hakimi.dreams.journal import SEARCH_LIMIT, Journal, local_day
from hakimi.dreams.materials import diary_images_tx, public_images
from hakimi.dreams.types import DAY, DreamSettings, Image, Preview
from tests.test_admin import admin_api as admin_api
from tests.test_dreams import seed
from tests.test_dreams_admin import BASE, Admin
from tests.test_dreams_materials import _summary


async def test_search_has_one_fixed_decrypt_window_after_sql_filter(
    admin_api: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, gateway = admin_api
    journal: Journal = app.state.service.dreams.journal
    store = journal.store
    draft = preview(Preview(world="雪夜邮局", seed=14))
    now = time.time()
    key = "test-search"
    blob = journal._seal(key, key, draft)
    # Most of these deliberately have a foreign context. The query still
    # has to stay bounded and page only actual, authenticated matches.
    records = [
        (
            str(i),
            str(i),
            local_day(now),
            "sleep" if i % 2 else "day_rest",
            now - i,
            now - i,
            now + DAY,
            journal._seal(str(i), str(i), draft) if i % 5 == 1 else blob,
        )
        for i in range(5000)
    ]
    async with store.transaction():
        await store.db.executemany(
            "INSERT INTO dream_entries(window,id,day,rest_kind,created_at,fresh_at,expires_at,"
            "payload) VALUES(?,?,?,?,?,?,?,?)",
            records,
        )
    spy = Mock(wraps=store.vault.open)
    monkeypatch.setattr(store.vault, "open", spy)
    changes = store.db.total_changes
    for offset in (0, 12, 9999):
        spy.reset_mock()
        response = await client.post(
            BASE + "/entries/query",
            json={
                "keyword": "  " + draft.body[10:17] + "  ",
                "offset": offset,
                "limit": 6,
                "rest_kind": "sleep",
            },
        )
        result = response.json()
        assert result["searched"] == SEARCH_LIMIT == 240 and result["truncated"]
        assert spy.call_count == SEARCH_LIMIT
        expected = [str(i) for i in range(1, 480, 2) if i % 5 == 1]
        assert result["total"] == len(expected)
        assert [r["id"] for r in result["items"]] == expected[offset : offset + 6]
        assert draft.body not in response.text
    spy.reset_mock()
    response = await client.post(BASE + "/entries/query", json={"keyword": "x" * 49})
    assert response.status_code == 400 and not spy.called
    response = await client.post(BASE + "/entries/query", json={"keyword": "   ", "limit": 3})
    assert response.json()["total"] == 5000 and spy.call_count == 3
    assert store.db.total_changes == changes
    assert not gateway.calls


async def test_real_marker_withdrawal_even_when_another_motif_matches(
    admin_api: Admin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client, gateway = admin_api
    svc = app.state.service
    journal = svc.dreams.journal
    now = time.time() - 10
    await svc.diary.patrol("first", "星星不是可公开的来源原文", now=now)
    await svc.diary.patrol("second", "星星", now=now)
    await _summary(svc.diary, now, "雪花")
    async with svc.store.lock:
        signals = await diary_images_tx(svc.diary, DreamSettings(group_activity=False), now)
    first = next(i for i in signals if i.origin == "patrol")
    summary = next(i for i in signals if i.origin == "summary")
    draft = compose(17, [first, summary])
    assert first.proof and draft
    entry = await seed(journal, now, draft=draft)
    path = BASE + "/entries/" + entry
    detail = await client.get(path)
    assert first.proof not in detail.text and "proof" not in detail.text
    assert "valid_until" not in detail.text
    verify = path + "/verify"
    assert (
        await client.get(verify, headers={"Authorization": "Bearer invalid"})
    ).status_code == 401
    changes = svc.store.db.total_changes
    result = await client.get(verify)
    assert {i["status"] for i in result.json()["items"]} == {"candidate"}
    assert "来源原文" not in result.text and first.proof not in result.text
    assert not gateway.calls and svc.store.db.total_changes == changes
    hidden = (await svc.store.one("SELECT id FROM roaming_events ORDER BY rowid DESC LIMIT 1"))[0]
    monkeypatch.setattr(svc.diary, "withheld_milestone_keys_tx", AsyncMock(return_value={hidden}))
    opened = Mock(wraps=svc.store.vault.open)
    monkeypatch.setattr(svc.store.vault, "open", opened)
    result = await client.get(verify)
    assert {i["status"] for i in result.json()["items"]} == {"withdrawn"}
    assert hidden not in result.text and all(
        call.args[0] != hidden for call in opened.call_args_list
    )
    await journal.save(DreamSettings(patrol=False, summaries=False), 0, now)
    assert {i["status"] for i in (await client.get(verify)).json()["items"]} == {"disabled"}
    await journal.save(DreamSettings(), 1, now)
    monkeypatch.setattr("hakimi.dreams.admin.time", Mock(time=Mock(return_value=now + 9 * DAY)))
    assert {i["status"] for i in (await client.get(verify)).json()["items"]} == {"expired"}
    await journal.delete(entry)
    assert (await client.get(verify)).status_code == 404


async def test_ledger_expiry_and_public_lookup_failure_use_no_private_fallback(
    admin_api: Admin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client, _ = admin_api
    svc = app.state.service
    now = time.time() - 600
    await svc.event_ledger.post(
        "automation_bridge",
        "mc_strategy_plan",
        "写着灯塔的愿望",
        now=now,
        ttl_seconds=300,
        wake_planner=False,
    )
    remote = AsyncMock(return_value=["一首歌里的纸船"])
    monkeypatch.setattr(svc.memory_hub, "public_experience_summaries", remote)
    signals = await public_images(svc, DreamSettings(), now)
    assert {i.origin for i in signals} == {"zone0", "ledger"}
    entry = await seed(svc.dreams.journal, now, draft=compose(14, signals))
    remote.side_effect = TimeoutError
    ledger = AsyncMock(side_effect=AssertionError("expired items never need lookup"))
    monkeypatch.setattr(svc.event_ledger, "read", ledger)
    path = BASE + "/entries/" + entry + "/verify"
    response = await client.get(path)
    assert {i["origin"]: i["status"] for i in response.json()["items"]} == {
        "ledger": "expired",
        "zone0": "unavailable",
    }
    ledger.assert_not_called()
    assert "一首歌" not in response.text and "愿望" not in response.text


async def test_collection_race_revalidates_deletion_and_disabled_settings(
    admin_api: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, _ = admin_api
    svc = app.state.service
    journal = svc.dreams.journal
    now = time.time()
    draft = compose(9, [Image(motif="雪花", origin="zone0")])
    entry = await seed(journal, now, draft=draft)
    path = BASE + "/entries/" + entry + "/verify"

    async def disable(*, now: float) -> list[str]:
        assert not svc.store.lock.locked()
        await journal.save(DreamSettings(zone0=False), 0, now)
        return ["雪花"]

    monkeypatch.setattr(svc.memory_hub, "public_experience_summaries", disable)
    assert (await client.get(path)).status_code == 409
    await journal.save(DreamSettings(), 1, now)

    async def remove(*, now: float) -> list[str]:
        await journal.delete(entry)
        return ["雪花"]

    monkeypatch.setattr(svc.memory_hub, "public_experience_summaries", remove)
    assert (await client.get(path)).status_code == 404
