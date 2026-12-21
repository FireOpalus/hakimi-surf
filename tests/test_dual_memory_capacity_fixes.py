"""Tests for DualMemory P2 #4 (stale replay) and P2 #5 (strict 512 active capacity cap)."""

from __future__ import annotations

import time

import pytest

from hakimi import dual_memory
from hakimi.dual_memory import Extraction, seal_vector_blob, vector
from hakimi.models import Message
from hakimi.security import Rejected
from hakimi.session_manager import SessionManager


def _group_msg(conv_id: str = "40000", user_id: str = "30000") -> Message:
    return Message(
        platform="onebot",
        bot_id="10000",
        user_id=user_id,
        kind="group",
        conversation_id=conv_id,
        event_id="ev-cap-1",
        text="容量测试",
        addressed=True,
        created_at=1_796_700_000.0,
    )


async def _seed_active_chronicles(
    sessions: SessionManager,
    msg: Message,
    *,
    count: int,
    locked_indices: set[int] | None = None,
    base_ts: float = 1_790_000_000.0,
) -> list[str]:
    locked_set = locked_indices or set()
    ids: list[str] = []
    async with sessions.database(msg, preserve_history=True) as (db, key):
        await sessions.dual._ensure_archived_columns(db)
        for i in range(count):
            topic = f"活跃事件{i}"
            ident = sessions.vault.digest("chronicle-topic", key, "event", topic.lower())[:24]
            ids.append(ident)
            data = {
                "topic": topic,
                "category": "event",
                "text": f"活跃事件内容 {i}",
                "tags": [f"t{i}"],
                "evidence_seqs": [],
            }
            ts = base_ts + float(i * 10)
            await db.execute(
                "INSERT INTO chronicle_events("
                "id,payload,vector,heat,created,updated,locked,deleted,source_id,archived"
                ") VALUES (?,?,?,?,?,?,?,0,'seed',0)",
                (
                    ident,
                    sessions.vault.seal(key + ":e:" + ident, data),
                    seal_vector_blob(sessions.vault, key + ":v:" + ident, vector(data["text"])),
                    1 + i,
                    ts,
                    ts,
                    1 if i in locked_set else 0,
                ),
            )
    return ids


async def _seed_active_profiles(
    sessions: SessionManager,
    msg: Message,
    *,
    count: int,
    locked_indices: set[int] | None = None,
    base_ts: float = 1_790_000_000.0,
) -> list[tuple[str, str]]:
    locked_set = locked_indices or set()
    pairs: list[tuple[str, str]] = []
    async with sessions.database(msg, preserve_history=True) as (db, key):
        await sessions.dual._ensure_archived_columns(db)
        for i in range(count):
            uid = str(50000 + i)
            slot = "preferences"
            pairs.append((uid, slot))
            ts = base_ts + float(i * 10)
            await db.execute(
                "INSERT INTO member_profiles("
                "member_id,slot,payload,expires,locked,deleted,updated,source_id,archived"
                ") VALUES (?,?,?,0,?,0,?,'seed',0)",
                (
                    uid,
                    slot,
                    sessions.vault.seal(key + f":p:{uid}:{slot}", {"text": f"偏好 {i}"}),
                    1 if i in locked_set else 0,
                    ts,
                ),
            )
    return pairs


async def _prepare_commit_job(
    sessions: SessionManager,
    msg: Message,
    *,
    uid: str,
    text: str,
    slice_created: float,
) -> tuple[dict, int]:
    async with sessions.database(msg, preserve_history=True) as (db, key):
        cur = await db.execute(
            "INSERT INTO recent_messages(payload,expires) VALUES (?,?)",
            (
                sessions.vault.seal(
                    key,
                    {
                        "role": "user",
                        "user_id": uid,
                        "speaker": f"成员{uid}",
                        "text": text,
                        "event_id": f"ev-{uid}-{slice_created}",
                    },
                ),
                time.time() + 86400,
            ),
        )
        seq = int(cur.lastrowid)
        await db.execute(
            "UPDATE memory_message_times SET created=? WHERE seq=?", (slice_created, seq)
        )
    slice_id = await sessions.dual.snapshot_cold(msg, force=True)
    assert slice_id is not None
    job = await sessions.dual.claim(msg)
    assert job is not None
    job["created"] = slice_created
    for m in job["messages"]:
        if m["seq"] == seq:
            m["memory_created_at"] = slice_created
    return job, seq


async def test_p2_4_stale_replay_in_record_chronicle_and_commit_never_evicts_or_bumps(
    settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dual_memory, "MAX_ENTRIES", 3)
    sessions = SessionManager(settings, store)
    msg = _group_msg("41001")
    await sessions.remember(msg, "开始", "好呀")
    base_ts = time.time() - 1000.0
    active_ids = await _seed_active_chronicles(sessions, msg, count=3, base_ts=base_ts)

    # Seed one archived and one soft-deleted chronicle with newer updated timestamps.
    async with sessions.database(msg, preserve_history=True) as (db, key):
        arch_id = sessions.vault.digest("chronicle-topic", key, "event", "旧归档主题")[:24]
        del_id = sessions.vault.digest("chronicle-topic", key, "event", "旧删除主题")[:24]
        for ident, topic, deleted, archived in (
            (arch_id, "旧归档主题", 0, 1),
            (del_id, "旧删除主题", 1, 0),
        ):
            await db.execute(
                "INSERT INTO chronicle_events("
                "id,payload,vector,heat,created,updated,locked,deleted,source_id,archived"
                ") VALUES (?,?,?,1,?,?,0,?,'seed',?)",
                (
                    ident,
                    sessions.vault.seal(
                        key + ":e:" + ident,
                        {"topic": topic, "category": "event", "text": "较新版本", "tags": []},
                    ),
                    seal_vector_blob(sessions.vault, key + ":v:" + ident, vector("较新版本")),
                    base_ts + 500.0,
                    base_ts + 500.0,
                    deleted,
                    archived,
                ),
            )
        async with db.execute("SELECT version FROM rolling_state") as cur:
            ver_before = (await cur.fetchone())[0]

    # 1. record_chronicle stale replay on BOTH archived and deleted rows:
    #    must return False, preserve all 3 active rows, and NOT bump rolling_state.version.
    for topic in ("旧归档主题", "旧删除主题"):
        ok = await sessions.dual.record_chronicle(
            msg,
            topic=topic,
            text="过期的历史回放",
            category="event",
            created_at=base_ts + 100.0,
        )
        assert ok is False

    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute("SELECT version FROM rolling_state") as cur:
            assert (await cur.fetchone())[0] == ver_before
        async with db.execute(
            "SELECT id FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert {r[0] for r in await cur.fetchall()} == set(active_ids)

    # 2. commit() stale replay on archived + deleted rows must NOT evict any active row!
    job, seq = await _prepare_commit_job(
        sessions,
        msg,
        uid="30000",
        text="这是一条旧切片的消息",
        slice_created=base_ts + 200.0,
    )
    ext = Extraction.model_validate(
        {
            "profiles": [],
            "chronicles": [
                {
                    "topic": "旧归档主题",
                    "category": "event",
                    "text": "切片里的旧回放1",
                    "tags": ["旧"],
                    "evidence_seqs": [seq],
                },
                {
                    "topic": "旧删除主题",
                    "category": "event",
                    "text": "切片里的旧回放2",
                    "tags": ["旧"],
                    "evidence_seqs": [seq],
                },
            ],
        }
    )
    assert await sessions.dual.commit(msg, job, ext) is True

    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute(
            "SELECT id FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert {r[0] for r in await cur.fetchall()} == set(active_ids)
        async with db.execute(
            "SELECT id, deleted, archived FROM chronicle_events WHERE id IN (?,?)",
            (arch_id, del_id),
        ) as cur:
            states = {r[0]: (r[1], r[2]) for r in await cur.fetchall()}
        assert states[arch_id] == (0, 1)
        assert states[del_id] == (1, 0)


async def test_p2_5_full_locked_chronicles_and_profiles_strict_cap(
    settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dual_memory, "MAX_ENTRIES", 3)
    sessions = SessionManager(settings, store)
    msg = _group_msg("41002")
    await sessions.remember(msg, "满载锁定测试", "收到")
    base_ts = time.time() - 1000.0

    # Fill chronicles and profiles to cap with ALL active entries locked=1.
    await _seed_active_chronicles(sessions, msg, count=3, locked_indices={0, 1, 2}, base_ts=base_ts)
    await _seed_active_profiles(sessions, msg, count=3, locked_indices={0, 1, 2}, base_ts=base_ts)

    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute("SELECT version FROM rolling_state") as cur:
            ver_before = (await cur.fetchone())[0]

    # 1. record_chronicle on full-locked DB MUST return False without modifying DB or version.
    rec = await sessions.dual.record_chronicle(
        msg,
        topic="全锁直写应拒绝",
        text="不允许突破活跃上限",
        category="event",
        created_at=base_ts + 500.0,
    )
    assert rec is False
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute("SELECT version FROM rolling_state") as cur:
            assert (await cur.fetchone())[0] == ver_before
        async with db.execute(
            "SELECT COUNT(*) FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert (await cur.fetchone())[0] == 3
        async with db.execute("SELECT COUNT(*) FROM chronicle_events") as cur:
            assert (await cur.fetchone())[0] == 3

    # 2. commit() on full-locked DB MUST preserve extracted profile & chronicle as archived=1
    #    so active counts stay strictly == MAX_ENTRIES (3) while LLM work is never lost.
    job, seq = await _prepare_commit_job(
        sessions,
        msg,
        uid="60001",
        text="我最喜欢喝抹茶拿铁，今天群里开了新坑",
        slice_created=base_ts + 600.0,
    )
    ext = Extraction.model_validate(
        {
            "profiles": [
                {
                    "member_id": "60001",
                    "slot": "preferences",
                    "text": "喜欢喝抹茶拿铁",
                    "evidence_seq": seq,
                    "quote": "我最喜欢喝抹茶拿铁",
                    "basis": "self_report",
                    "valid_days": 0,
                }
            ],
            "chronicles": [
                {
                    "topic": "全锁提炼归档保留",
                    "category": "event",
                    "text": "今天群里开了新坑并保留在冷归档中",
                    "tags": ["冷归档"],
                    "evidence_seqs": [seq],
                }
            ],
        }
    )
    assert await sessions.dual.commit(msg, job, ext) is True

    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute(
            "SELECT COUNT(*) FROM member_profiles WHERE deleted=0 AND archived=0"
        ) as cur:
            assert (await cur.fetchone())[0] == 3
        async with db.execute(
            "SELECT archived FROM member_profiles WHERE member_id='60001' AND slot='preferences'"
        ) as cur:
            assert (await cur.fetchone())[0] == 1
        async with db.execute(
            "SELECT COUNT(*) FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert (await cur.fetchone())[0] == 3
        async with db.execute(
            "SELECT COUNT(*) FROM chronicle_events WHERE deleted=0 AND archived=1"
        ) as cur:
            assert (await cur.fetchone())[0] == 1

    # 3. Updating an already-active UNLOCKED chronicle succeeds even if remaining slots are locked.
    async with sessions.database(msg, preserve_history=True) as (db, key):
        id0 = sessions.vault.digest("chronicle-topic", key, "event", "活跃事件0")[:24]
        await db.execute("UPDATE chronicle_events SET locked=0 WHERE id=?", (id0,))
    assert (
        await sessions.dual.record_chronicle(
            msg,
            topic="活跃事件0",
            text="原位更新活跃事件0",
            category="event",
            created_at=base_ts + 700.0,
        )
        is True
    )
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute(
            "SELECT COUNT(*) FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert (await cur.fetchone())[0] == 3


async def test_p2_5_edit_many_reactivation_capacity_and_batch_atomicity(
    settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dual_memory, "MAX_ENTRIES", 3)
    sessions = SessionManager(settings, store)
    msg = _group_msg("41003")
    await sessions.remember(msg, "编辑容量测试", "收到")
    base_ts = time.time() - 1000.0

    # Seed 3 active chronicles & 3 active profiles (0 unlocked, 1 & 2 locked).
    c_ids = await _seed_active_chronicles(
        sessions, msg, count=3, locked_indices={1, 2}, base_ts=base_ts
    )
    p_pairs = await _seed_active_profiles(
        sessions, msg, count=3, locked_indices={1, 2}, base_ts=base_ts
    )

    # Seed 2 archived chronicles (c_arch_locked, c_arch_free) + 1 deleted chronicle (c_del)
    # and 1 archived profile + 1 deleted profile.
    async with sessions.database(msg, preserve_history=True) as (db, key):
        for cid, locked, deleted, archived in (
            ("c_arch_locked", 1, 0, 1),
            ("c_arch_free", 0, 0, 1),
            ("c_del", 0, 1, 0),
        ):
            await db.execute(
                "INSERT INTO chronicle_events("
                "id,payload,vector,heat,created,updated,locked,deleted,source_id,archived"
                ") VALUES (?,?,?,5,?,?,?,?, 'seed',?)",
                (
                    cid,
                    sessions.vault.seal(
                        key + ":e:" + cid,
                        {"topic": cid, "category": "event", "text": cid, "tags": []},
                    ),
                    seal_vector_blob(sessions.vault, key + ":v:" + cid, vector(cid)),
                    base_ts,
                    base_ts,
                    locked,
                    deleted,
                    archived,
                ),
            )
        for uid, deleted, archived in (("70001", 0, 1), ("70002", 1, 0)):
            await db.execute(
                "INSERT INTO member_profiles("
                "member_id,slot,payload,expires,locked,deleted,updated,source_id,archived"
                ") VALUES (?,'preferences',?,0,0,?,?,'seed',?)",
                (
                    uid,
                    sessions.vault.seal(key + f":p:{uid}:preferences", {"text": f"p-{uid}"}),
                    deleted,
                    base_ts,
                    archived,
                ),
            )

    # 1. Batch [unarchive c_arch_locked, unarchive c_arch_free]:
    #    Step 1 archives c_ids[0] and makes all 3 active entries locked;
    #    Step 2 MUST reject with memory_capacity_full AND roll back Step 1 completely!
    v1 = (await sessions.dual.view(msg, include_archived=True))["version"]
    with pytest.raises(Rejected, match="memory_capacity_full"):
        await sessions.dual.edit_many(
            msg,
            [
                {"id": "e:c_arch_locked", "action": "unarchive"},
                {"id": "e:c_arch_free", "action": "unarchive"},
            ],
            v1,
        )
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute("SELECT version FROM rolling_state") as cur:
            assert (await cur.fetchone())[0] == v1
        async with db.execute(
            "SELECT id FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert {r[0] for r in await cur.fetchall()} == set(c_ids)

    # 2. Batch [unarchive c_arch_free, unlock c_ids[0]]:
    #    Step 1 auto-archives c_ids[0]; Step 2 MUST read live archived=1 so c_ids[0] stays archived!
    res = await sessions.dual.edit_many(
        msg,
        [
            {"id": "e:c_arch_free", "action": "unarchive"},
            {"id": f"e:{c_ids[0]}", "action": "unlock"},
        ],
        v1,
    )
    assert res["status"] == "saved"
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute(
            "SELECT id FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert {r[0] for r in await cur.fetchall()} == {c_ids[1], c_ids[2], "c_arch_free"}
        async with db.execute("SELECT archived FROM chronicle_events WHERE id=?", (c_ids[0],)) as c:
            assert (await c.fetchone())[0] == 1

    # 3. Edit a deleted chronicle -> auto-archives unlocked active (c_arch_free) and locks c_del.
    #    Now ALL 3 active chronicles are locked!
    res2 = await sessions.dual.edit_many(
        msg,
        [{"id": "e:c_del", "action": "edit", "text": "人工复活的编年史"}],
        res["version"],
    )
    assert res2["status"] == "saved"
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute(
            "SELECT id, locked FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            rows = dict(await cur.fetchall())
        assert rows == {c_ids[1]: 1, c_ids[2]: 1, "c_del": 1}

    # 4. Now all 3 active chronicles are locked: BOTH unarchive AND edit-archived MUST reject!
    with pytest.raises(Rejected, match="memory_capacity_full"):
        await sessions.dual.edit_many(
            msg, [{"id": "e:c_arch_free", "action": "unarchive"}], res2["version"]
        )
    with pytest.raises(Rejected, match="memory_capacity_full"):
        await sessions.dual.edit_many(
            msg,
            [{"id": "e:c_arch_free", "action": "edit", "text": "试图绕过上限"}],
            res2["version"],
        )

    # 5. Batch [delete locked active, unarchive archived] frees a slot first -> SUCCEEDS!
    res3 = await sessions.dual.edit_many(
        msg,
        [
            {"id": f"e:{c_ids[1]}", "action": "delete"},
            {"id": "e:c_arch_free", "action": "unarchive"},
        ],
        res2["version"],
    )
    assert res3["status"] == "saved"
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute(
            "SELECT COUNT(*) FROM chronicle_events WHERE deleted=0 AND archived=0"
        ) as cur:
            assert (await cur.fetchone())[0] == 3

    # 6. Profile reactivation via edit_many:
    #    - edit deleted profile 70002 -> auto-archives unlocked p_pairs[0], locks 70002.
    res4 = await sessions.dual.edit_many(
        msg,
        [{"id": "p:70002:preferences", "action": "edit", "text": "复活画像"}],
        res3["version"],
    )
    assert res4["status"] == "saved"
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute(
            "SELECT member_id FROM member_profiles WHERE deleted=0 AND archived=0"
        ) as cur:
            assert {r[0] for r in await cur.fetchall()} == {
                p_pairs[1][0],
                p_pairs[2][0],
                "70002",
            }
    #    - now all 3 active profiles are locked -> unarchive & edit on archived 70001 reject!
    with pytest.raises(Rejected, match="memory_capacity_full"):
        await sessions.dual.edit_many(
            msg, [{"id": "p:70001:preferences", "action": "unarchive"}], res4["version"]
        )
    with pytest.raises(Rejected, match="memory_capacity_full"):
        await sessions.dual.edit_many(
            msg,
            [{"id": "p:70001:preferences", "action": "edit", "text": "强制复活"}],
            res4["version"],
        )


async def test_p2_5_stats_in_db_reports_true_counts_without_limit_masking(
    settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dual_memory, "MAX_ENTRIES", 3)
    sessions = SessionManager(settings, store)
    msg = _group_msg("41004")
    await sessions.remember(msg, "统计测试", "收到")
    # Seed 5 active chronicles and 4 active profiles directly via SQL (exceeding MAX_ENTRIES=3)
    await _seed_active_chronicles(sessions, msg, count=5)
    await _seed_active_profiles(sessions, msg, count=4)

    st = await sessions.dual.stats(msg)
    assert st["dual_entries_count"] == 9
    expected_chars = sum(len(f"活跃事件内容 {i}") for i in range(5)) + sum(
        len(f"偏好 {i}") for i in range(4)
    )
    assert st["dual_chars"] == expected_chars
