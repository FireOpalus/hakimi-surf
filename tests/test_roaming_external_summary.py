"""Tests for PatrolDiary.apply_external_summary and automation_diary_skip_paid_llm."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hakimi.diary_sync import DiaryDriveSync
from hakimi.roaming_logger import PatrolDiary
from hakimi.security import Rejected
from tests.fakes import FakeGateway


def _ts(value: str) -> float:
    return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class _FakeDrive:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def sync_day(self, day: str, text: str) -> str:
        self.calls.append((day, text))
        return f"file-{day}"


class _DiaryHarness(PatrolDiary):
    def __init__(self, settings: Any, store: Any, drive: Any = None, *, gateway: Any = None):
        super().__init__(settings, store, gateway=gateway)
        self.drive = drive
        self._sync = DiaryDriveSync(self, drive, store) if drive is not None else None

    async def sync_due(self, *, now: float, force: bool = False) -> str:
        await self.prepare_due(now=now, force=force)
        assert self._sync is not None
        return await self._sync.sync_due(now=now, force=force)


class _RecordingMemoryHub:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    async def record_self_experience(self, **kwargs: Any) -> None:
        self.calls.append(dict(kwargs))
        if self.fail:
            raise RuntimeError("memory_hub_unavailable")


async def test_apply_external_summary_valid_renders_marks_dirty_and_records_self_memory(
    settings: Any, store: Any
) -> None:
    s = settings.model_copy(update={"roaming_enabled": False})
    diary = PatrolDiary(s, store)
    hub = _RecordingMemoryHub()
    diary.memory_hub = hub  # type: ignore[attr-defined]
    await diary.initialize()

    day = "2026-12-22"
    now = _ts("2026-12-22T23:56:00")
    before_ver = diary.day_version(day)

    res = await diary.apply_external_summary(
        day,
        "今天在 B 站巡逻了几个科普视频，还在 MC 里攒齐了铁锭 <script>alert(1)</script> ```code```",
        now=now,
        source="automation_bridge",
    )
    assert res["status"] == "applied"
    assert res["day"] == day
    assert res["source"] == "automation_bridge"
    assert res["replaced"] is False
    assert res["chars"] > 0
    assert diary.day_version(day) == before_ver + 1

    # Encrypted in roaming_summaries, public marker in roaming_public_summaries, day registered.
    row = await store.one(
        "SELECT status, payload, created FROM roaming_summaries WHERE day=?", (day,)
    )
    assert row is not None
    assert row["status"] == "done"
    assert row["created"] == pytest.approx(now)
    assert "科普视频".encode() not in row["payload"]

    pub_row = await store.one("SELECT day FROM roaming_public_summaries WHERE day=?", (day,))
    assert pub_row is not None
    day_row = await store.one("SELECT day FROM roaming_days WHERE day=?", (day,))
    assert day_row is not None

    # Renders cleanly even when roaming_enabled=False (external summaries are strictly public).
    rendered = await diary.render(day)
    assert "## 每日总结" in rendered
    assert "科普视频" in rendered
    assert "<script>" not in rendered
    assert "```" not in rendered
    assert "2026-12-22 23:56" in rendered

    # Best-effort self experience recorded with matching patrol_diary contract.
    assert len(hub.calls) == 1
    call = hub.calls[0]
    assert call["source"] == "patrol_diary"
    assert call["topic"] == f"漫游日记:{day}"
    assert call["event_type"] == "patrol_diary_summary"
    assert call["domain_scope"] == "patrol_diary"
    assert call["visibility_tier"] == "self_personal"
    assert call["category"] == "experience"
    assert call["tags"] == ("patrol_diary", "漫游日记")
    assert call["project_to_public"] is False
    assert call["dedupe_key"] == f"patrol-diary:{day}"
    assert call["now"] == pytest.approx(now)

    # Best-effort: memory_hub exception must not abort persistence on another day.
    hub.fail = True
    res2 = await diary.apply_external_summary("2026-12-23", "第二天顺利完成巡逻总结喵", now=now)
    assert res2["status"] == "applied"
    assert "第二天顺利完成巡逻总结" in await diary.render("2026-12-23")


async def test_apply_external_summary_rejects_invalid_day_empty_and_secrets(
    settings: Any, store: Any
) -> None:
    diary = PatrolDiary(settings, store)
    await diary.initialize()

    for bad_day in ("", "2026-13-01", "2026-02-30", "2026/12/22", "2026-1-1", "../2026-12-22"):
        with pytest.raises(Rejected) as exc_info:
            await diary.apply_external_summary(bad_day, "正常的每日总结")
        assert str(exc_info.value) == "invalid_day"

    for empty_summary in ("", "   \n\t  ", "\x00\x01"):
        with pytest.raises(Rejected) as exc_info:
            await diary.apply_external_summary("2026-12-22", empty_summary)
        assert str(exc_info.value) == "invalid_output"

    secret_val = settings.gemini_api_key.get_secret_value()
    for leaky in (
        f"总结里混入了密钥 {secret_val}",
        "记录 api_key: supersecretvalue12345",
        "意外包含 sk-1234567890abcdef1234",
        "Authorization Bearer my_secret_token_value",
        "AIzaSyDummyKeyValue1234567890abcd",
        "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----",
    ):
        with pytest.raises(Rejected) as exc_info:
            await diary.apply_external_summary("2026-12-22", leaky)
        assert str(exc_info.value) in {"credential_in_memory", "invalid_output"}

    # Nothing committed on rejected attempts.
    assert await store.one("SELECT 1 FROM roaming_summaries WHERE day='2026-12-22'") is None


async def test_apply_external_summary_duplicate_skipped_and_failed_overwritten(
    settings: Any, store: Any
) -> None:
    diary = PatrolDiary(settings, store)
    await diary.initialize()

    day = "2026-12-22"
    now = _ts("2026-12-22T23:55:00")
    first = await diary.apply_external_summary(day, "第一版公开总结", now=now)
    assert first["status"] == "applied"
    ver_after_first = diary.day_version(day)

    dup = await diary.apply_external_summary(day, "第二版尝试覆盖", now=now + 60)
    assert dup == {"status": "already_done", "day": day}
    assert diary.day_version(day) == ver_after_first
    rendered = await diary.render(day)
    assert "第一版公开总结" in rendered
    assert "第二版尝试覆盖" not in rendered

    # Failed / attempted rows respect overwrite_failed flag.
    for status in ("failed", "attempted"):
        target_day = "2026-12-20" if status == "failed" else "2026-12-21"
        async with store.transaction():
            await store.db.execute(
                "INSERT INTO roaming_summaries(day, source_digest, payload, status, created) "
                "VALUES (?,?,NULL,?,?)",
                (target_day, "seed-digest", status, now),
            )
        skipped = await diary.apply_external_summary(
            target_day, "不覆盖旧状态", now=now + 10, overwrite_failed=False
        )
        assert skipped == {
            "status": "skipped",
            "day": target_day,
            "existing_status": status,
        }
        overwritten = await diary.apply_external_summary(
            target_day, f"覆盖了之前的 {status} 状态总结", now=now + 20, overwrite_failed=True
        )
        assert overwritten["status"] == "applied"
        assert overwritten["replaced"] is True
        page = await diary.render(target_day)
        assert f"覆盖了之前的 {status} 状态总结" in page


async def test_automation_diary_skip_paid_llm_delegates_and_allows_external_summary(
    settings: Any, store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    drive = _FakeDrive()
    gw = FakeGateway()
    s = settings.model_copy(update={"roaming_enabled": False})
    object.__setattr__(s, "automation_diary_skip_paid_llm", True)
    diary = _DiaryHarness(s, store, drive, gateway=gw)
    await diary.initialize()

    day = "2026-12-22"
    morning = _ts("2026-12-22T10:00:00")
    night = _ts("2026-12-22T23:55:00")
    await diary.patrol("p1", "公开巡逻看到有趣的手工教程", now=morning)

    with caplog.at_level(logging.INFO, logger="hakimi"):
        outcome = await diary.sync_due(now=night)
        # Repeated 30s prepare_due() polls must not spam the delegated log for the same day.
        await diary.prepare_due(now=night + 30)
        await diary.prepare_due(now=night + 60)

    assert gw.calls == []
    delegated_logs = [
        rec.getMessage()
        for rec in caplog.records
        if f"event=diary_summary_delegated_to_automation day={day}" in rec.getMessage()
    ]
    assert len(delegated_logs) == 1
    # No 'attempted' stub inserted, yet raw daily logs still synced to Drive without stalling.
    assert await store.one("SELECT * FROM roaming_summaries WHERE day=?", (day,)) is None
    assert outcome == "uploaded"
    assert len(drive.calls) == 1
    assert "手工教程" in drive.calls[-1][1]
    assert "## 每日总结" not in drive.calls[-1][1]

    # Later overnight Automation delivers the external summary cleanly.
    next_morning = _ts("2026-12-23T00:15:00")
    applied = await diary.apply_external_summary(
        day, "夜间自动化复盘：今天看了手工教程，干货满满。", now=next_morning
    )
    assert applied["status"] == "applied"
    assert applied["replaced"] is False

    # Next sync uploads the updated closed-day page with the external summary, still 0 LLM calls.
    outcome2 = await diary.sync_due(now=next_morning + 60)
    assert gw.calls == []
    assert outcome2 == "uploaded"
    day_uploads = [text for synced_day, text in drive.calls if synced_day == day]
    assert len(day_uploads) == 2
    assert "## 每日总结" in day_uploads[-1]
    assert "夜间自动化复盘" in day_uploads[-1]


async def test_early_external_summary_skips_paid_daily_summary_even_when_flag_false(
    settings: Any, store: Any
) -> None:
    drive = _FakeDrive()
    gw = FakeGateway()
    s = settings.model_copy(update={"roaming_enabled": True})
    object.__setattr__(s, "automation_diary_skip_paid_llm", False)
    diary = _DiaryHarness(s, store, drive, gateway=gw)
    await diary.initialize()

    day = "2026-12-22"
    await diary.patrol("p1", "白天巡逻记录", now=_ts("2026-12-22T14:00:00"))
    await diary.apply_external_summary(
        day, "提前送达的外部公开总结", now=_ts("2026-12-22T22:00:00")
    )

    await diary.sync_due(now=_ts("2026-12-22T23:55:00"))
    await diary.prepare_due(now=_ts("2026-12-22T23:56:00"), force=True)
    assert gw.calls == []
    assert "提前送达的外部公开总结" in drive.calls[-1][1]
