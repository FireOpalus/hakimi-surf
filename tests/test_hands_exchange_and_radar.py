"""Comprehensive tests for Hermes `hands` Phase 1 Outbox, Phase 2 Topic Radar & Phase 3 Inbox."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from hakimi.plugin_bus.protocol import _build_action_args_model, _PluginHelloFrame
from hakimi_plugin_sdk import BlobResult, PluginRpcError
from plugins.hands.exchange import (
    ExchangeError,
    HandsExchange,
    sanitize_inbox_filename,
    validate_outbox_filename,
)
from plugins.hands.hermes_client import HermesChatResult, HermesClientError
from plugins.hands.plugin_main import (
    HANDS_MAX_BLOB_BYTES,
    RUN_TOPIC_ACTION_SCHEMA,
    STATE_KV_KEY,
    SUBSCRIBE_TOPIC_ACTION_SCHEMA,
    UNSUBSCRIBE_TOPIC_ACTION_SCHEMA,
    HandsPlugin,
)
from plugins.hands.radar import (
    MAX_RADAR_KV_BYTES,
    RADAR_TZ,
    STATE_RADAR_KV_KEY,
    TopicRadarStore,
    compute_next_run_at,
    is_no_update_response,
    validate_schedule,
)

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
_WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32
_PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
_ZIP_BYTES = b"PK\x03\x04" + b"\x00" * 64


class _ControllableHermes:
    """Fake Hermes client with programmable responses and optional outbox file writer."""

    def __init__(self) -> None:
        self.seq = 0
        self.created: list[dict[str, Any]] = []
        self.chats: list[tuple[str, str, str | None]] = []
        self.archived: list[str] = []
        self.deleted: list[str] = []
        self.reply_queue: list[str | Exception] = []
        self.on_chat: Any = None

    async def aclose(self) -> None:
        return None

    async def health_check(self) -> bool:
        return True

    async def create_session(
        self, *, title: str = "", system_prompt: str = "", session_id: str | None = None
    ) -> str:
        self.seq += 1
        sid = session_id or f"hs_{self.seq}"
        self.created.append({"sid": sid, "title": title, "system_prompt": system_prompt})
        return sid

    async def lock_model(
        self, session_id: str, *, model: str, provider: str = "google-ai-ultra"
    ) -> dict[str, Any]:
        return {"model": model, "provider": provider}

    async def fork_session(self, source_session_id: str, *, title: str = "") -> str:
        self.seq += 1
        return f"hs_fork_{self.seq}"

    async def chat(
        self,
        session_id: str,
        message: str,
        *,
        model: str | None = None,
        provider: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> HermesChatResult:
        self.chats.append((session_id, message, model))
        if callable(self.on_chat):
            self.on_chat(session_id, message)
        if self.reply_queue:
            nxt = self.reply_queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            content = nxt
        else:
            content = f"【结论摘要】已完成：{message[:40]}"
        return HermesChatResult(
            session_id=session_id,
            content=content,
            model=model or "gemini-4-hydrogen",
            provider=provider or "google-ai-ultra",
        )

    async def archive_session(self, session_id: str) -> bool:
        self.archived.append(session_id)
        return True

    async def delete_session(self, session_id: str) -> bool:
        self.deleted.append(session_id)
        return True


def _make_plugin(
    tmp_path: Path,
    *,
    enable_exchange: bool = True,
    max_concurrent: int = 2,
    clock_box: list[float] | None = None,
) -> tuple[HandsPlugin, _ControllableHermes, dict[str, Any], list[dict[str, Any]], Path, Path]:
    outbox = tmp_path / "outbox"
    inbox = tmp_path / "inbox"
    if enable_exchange:
        outbox.mkdir(parents=True, exist_ok=True)
        inbox.mkdir(parents=True, exist_ok=True)

    now_ref = clock_box if clock_box is not None else [1_770_000_000.0]
    hermes = _ControllableHermes()
    kv: dict[str, Any] = {}
    emitted: list[dict[str, Any]] = []

    plugin = HandsPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        token="test-token-123456",
        hermes_client=hermes,  # type: ignore[arg-type]
        max_concurrent_tasks=max_concurrent,
        outbox_dir=str(outbox) if enable_exchange else "",
        inbox_dir=str(inbox) if enable_exchange else "",
        clock=lambda: now_ref[0],
    )
    plugin.client._connected = True  # noqa: SLF001
    plugin.client._ws = object()  # noqa: SLF001
    plugin.client.state_get = AsyncMock(side_effect=lambda k: kv.get(k))  # type: ignore[method-assign]
    plugin.client.state_set = AsyncMock(side_effect=lambda k, v: kv.__setitem__(k, v))  # type: ignore[method-assign]
    plugin.client.push_status = AsyncMock()  # type: ignore[method-assign]
    plugin.client.report_activity = AsyncMock()  # type: ignore[method-assign]

    async def _capture(event_type: str, payload: dict[str, Any], **kwargs: Any) -> None:
        emitted.append({"event_type": event_type, "payload": payload, **kwargs})

    plugin.client.emit_world_event = AsyncMock(side_effect=_capture)  # type: ignore[method-assign]
    return plugin, hermes, kv, emitted, outbox, inbox


async def _wait_bg(plugin: HandsPlugin) -> None:
    tasks = list(plugin._bg_tasks.values())  # noqa: SLF001
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def test_hello_frame_capabilities_blob_limit_and_action_schemas(tmp_path: Path) -> None:
    plugin, *_ = _make_plugin(tmp_path)
    hello = plugin.client.hello_payload()
    validated = _PluginHelloFrame.model_validate(hello)
    assert "accepts_turn_attachments" in validated.capabilities
    assert "owner_context_only" in validated.capabilities
    assert "context_data" in validated.capabilities
    assert plugin.client.max_blob_bytes == HANDS_MAX_BLOB_BYTES == 15 * 1024 * 1024

    # All declared schemas must compile under PluginBus strict argument model builder.
    for action_decl in validated.actions:
        _build_action_args_model(action_decl.name, action_decl.arguments)

    sub_model = _build_action_args_model("hands.subscribe_topic", SUBSCRIBE_TOPIC_ACTION_SCHEMA)
    parsed_sub = sub_model(topic_key="arxiv-3d", goal="追踪最新 3D 论文")
    assert parsed_sub.schedule_kind == "daily"  # type: ignore[attr-defined]
    assert parsed_sub.weekday is None  # type: ignore[attr-defined]

    unsub_model = _build_action_args_model(
        "hands.unsubscribe_topic", UNSUBSCRIBE_TOPIC_ACTION_SCHEMA
    )
    assert unsub_model(topic_key="arxiv-3d").action == "delete"  # type: ignore[attr-defined]

    run_model = _build_action_args_model("hands.run_topic", RUN_TOPIC_ACTION_SCHEMA)
    assert run_model(topic_key="arxiv-3d").override_goal == ""  # type: ignore[attr-defined]


def test_exchange_outbox_security_guards(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    secret_dir = tmp_path / "outside_secrets"
    outbox.mkdir()
    secret_dir.mkdir()
    secret_file = secret_dir / "secret.md"
    secret_file.write_text("TOP SECRET OUTSIDE FILE", encoding="utf-8")

    ex = HandsExchange(outbox_dir=str(outbox), max_image_bytes=2048, max_doc_bytes=4096)
    run_dir = outbox / "h_sec1" / "r1"
    run_dir.mkdir(parents=True)

    # 1. Legitimate image & document files.
    (run_dir / "chart.png").write_bytes(_PNG_BYTES)
    (run_dir / "report.pdf").write_bytes(_PDF_BYTES)
    (run_dir / "summary.md").write_text("# 调研结论\n公开来源正常。", encoding="utf-8")

    # 2. Attack vectors that MUST be silently skipped / rejected:
    os.symlink(secret_file, run_dir / "sym_leak.md")
    os.link(secret_file, run_dir / "hardlink_leak.md")
    if hasattr(os, "mkfifo"):
        os.mkfifo(run_dir / "hang_fifo.md")
    (run_dir / ".env").write_text("API_SERVER_KEY=1234567890", encoding="utf-8")
    (run_dir / "auth.json").write_text('{"token":"abc"}', encoding="utf-8")
    (run_dir / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (run_dir / "spoof.png").write_bytes(b"NOT A PNG AT ALL")
    (run_dir / "spoof.pdf").write_bytes(b"NOT A PDF AT ALL")
    (run_dir / "oversized.png").write_bytes(_PNG_BYTES + b"\x00" * 3000)
    (run_dir / "leaked_key.md").write_text(
        "Here is AIzaSyD1234567890abcdef1234567890 in text", encoding="utf-8"
    )
    (run_dir / "nested").mkdir()
    (run_dir / "nested" / "ignored.md").write_text("nested", encoding="utf-8")

    arts = ex.scan_outbox("h_sec1", 1, now=1000.0)
    names = {a.filename for a in arts}
    assert names == {"chart.png", "report.pdf", "summary.md"}
    by_name = {a.filename: a for a in arts}
    assert by_name["chart.png"].kind == "image"
    assert by_name["chart.png"].mime_type == "image/png"
    assert by_name["report.pdf"].kind == "document"
    assert by_name["report.pdf"].mime_type == "application/pdf"

    # Reading valid artifact returns exact bytes.
    meta, raw = ex.read_artifact(by_name["chart.png"].artifact_id, now=1005.0)
    assert meta.filename == "chart.png"
    assert raw == _PNG_BYTES

    # TOCTOU modification after scan is caught by digest verification!
    (run_dir / "summary.md").write_text("tampered content", encoding="utf-8")
    with pytest.raises(ExchangeError) as exc_mod:
        ex.read_artifact(by_name["summary.md"].artifact_id, now=1006.0)
    assert exc_mod.value.code == "artifact_modified"

    # Symlinked task directory itself is rejected via O_NOFOLLOW.
    os.symlink(secret_dir, outbox / "h_symdir")
    assert ex.scan_outbox("h_symdir", 1, now=1007.0) == []

    # Path traversal rejected at validation layer.
    with pytest.raises(ExchangeError):
        ex.scan_outbox("../outside_secrets", 1, now=1008.0)
    assert validate_outbox_filename("../evil.md") is None
    assert validate_outbox_filename(".hidden.txt") is None
    assert validate_outbox_filename("state.db") is None


def test_exchange_outbox_max_files_and_total_cap(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    run_dir = outbox / "h_cap1" / "r1"
    run_dir.mkdir(parents=True)
    for i in range(6):
        p = run_dir / f"doc_{i}.md"
        p.write_text(f"report {i}", encoding="utf-8")
        os.utime(p, (1000 + i, 1000 + i))

    ex = HandsExchange(outbox_dir=str(outbox), max_outbox_files=4)
    arts = ex.scan_outbox("h_cap1", 1, now=2000.0)
    assert [a.filename for a in arts] == ["doc_0.md", "doc_1.md", "doc_2.md", "doc_3.md"]


@pytest.mark.asyncio
async def test_phase1_outbox_per_run_isolation_and_fetch_rpc(tmp_path: Path) -> None:
    plugin, hermes, _kv, emitted, outbox, _inbox = _make_plugin(tmp_path)

    # Turn 1 writes r1/chart1.png; Turn 2 (resumed) writes r2/report2.pdf.
    def _writer(_sid: str, message: str) -> None:
        if "第一轮" in message:
            # Find task_id from active tasks
            tid = next(iter(plugin.store.active_tasks))
            d = outbox / tid / "r1"
            d.mkdir(parents=True, exist_ok=True)
            (d / "chart1.png").write_bytes(_PNG_BYTES)
        elif "第二轮" in message:
            tid = next(iter(plugin.store.active_tasks))
            d = outbox / tid / "r2"
            d.mkdir(parents=True, exist_ok=True)
            (d / "report2.pdf").write_bytes(_PDF_BYTES)

    hermes.on_chat = _writer

    r1 = await plugin._handle_dispatch_action(  # noqa: SLF001
        {"arguments": {"goal": "第一轮画图", "mode": "task"}, "reply_scope": "owner:20000"}
    )
    tid = r1["details"]["task_id"]
    await _wait_bg(plugin)
    assert f"/opt/data/workspace/outbox/{tid}/r1" in hermes.created[-1]["system_prompt"]
    ev1 = emitted[-1]
    assert ev1["event_type"] == "hands_task_completed"
    assert len(ev1["payload"]["artifacts"]) == 1
    art1 = ev1["payload"]["artifacts"][0]
    assert art1["filename"] == "chart1.png"
    assert art1["kind"] == "image"

    # Fetch via hands.artifacts.fetch RPC -> BlobResult.
    blob_res = await plugin._rpc_artifacts_fetch({"artifact_id": art1["artifact_id"]})  # noqa: SLF001
    assert isinstance(blob_res, BlobResult)
    assert blob_res.blob == _PNG_BYTES
    assert blob_res.filename == "chart1.png"
    assert blob_res.mime_type == "image/png"
    assert blob_res.data["kind"] == "image"

    # Unknown artifact raises PluginRpcError.
    with pytest.raises(PluginRpcError) as exc_nf:
        await plugin._rpc_artifacts_fetch({"artifact_id": "0" * 32})  # noqa: SLF001
    assert exc_nf.value.code == "artifact_not_found"

    # Turn 2 resumed: receives r2 outbox hint and ONLY emits report2.pdf (never re-sends chart1).
    await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {"goal": "第二轮导出PDF", "resume_task_id": tid},
            "reply_scope": "owner:20000",
        }
    )
    await _wait_bg(plugin)
    assert f"/opt/data/workspace/outbox/{tid}/r2" in hermes.chats[-1][1]
    ev2 = emitted[-1]
    assert [a["filename"] for a in ev2["payload"]["artifacts"]] == ["report2.pdf"]
    assert plugin.store.recent_completed[0].artifact_count == 1


@pytest.mark.asyncio
async def test_phase3_inbox_staging_binding_prompt_injection_and_cleanup(tmp_path: Path) -> None:
    now_box = [1_770_000_000.0]
    plugin, hermes, _kv, _emitted, _outbox, inbox = _make_plugin(tmp_path, clock_box=now_box)

    # 1. Stage 2 attachments (1 PDF + 1 WEBP image) via attachments.stage RPC.
    s1 = await plugin._rpc_attachments_stage(  # noqa: SLF001
        {
            "batch_id": "batch_001",
            "filename": "../evil/季度财报.pdf",
            "mime_type": "application/pdf",
            "kind": "file",
            "index": 0,
            "blob": _PDF_BYTES,
        }
    )
    assert s1["ok"] is True
    assert s1["batch_id"] == "batch_001"
    assert s1["filename"] == "季度财报.pdf"
    assert s1["byte_size"] == len(_PDF_BYTES)

    s2 = await plugin._rpc_attachments_stage(  # noqa: SLF001
        {
            "batch_id": "batch_001",
            "filename": "chart.webp",
            "mime_type": "image/webp",
            "kind": "image",
            "index": 1,
            "blob": _WEBP_BYTES,
        }
    )
    assert s2["ok"] is True
    assert s2["kind"] == "image"
    assert s2["mime_type"] == "image/webp"

    # Verify strict 0o640 file mode and 0o750 dir mode.
    staged_file = inbox / "_staging" / "batch_001" / "chart.webp"
    assert staged_file.exists()
    assert stat.S_IMODE(staged_file.stat().st_mode) == 0o640
    assert stat.S_IMODE(staged_file.parent.stat().st_mode) == 0o750

    # Forbidden / secret attachments rejected at staging.
    with pytest.raises(PluginRpcError) as exc_env:
        await plugin._rpc_attachments_stage(  # noqa: SLF001
            {
                "batch_id": "batch_bad",
                "filename": ".env",
                "kind": "file",
                "index": 0,
                "blob": b"KEY=123",
            }
        )
    assert exc_env.value.code == "invalid_filename"

    with pytest.raises(PluginRpcError) as exc_secret:
        await plugin._rpc_attachments_stage(  # noqa: SLF001
            {
                "batch_id": "batch_bad",
                "filename": "notes.txt",
                "kind": "file",
                "index": 0,
                "blob": b"my secret is sk-proj-1234567890abcdef1234567890",
            }
        )
    assert exc_secret.value.code == "sensitive_content_blocked"

    with pytest.raises(ExchangeError):
        sanitize_inbox_filename("payload.sh", kind="file")

    # 2. Dispatch with server-verified staged_attachments -> binds to inbox/<tid>/ & injects prompt.
    r = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {"goal": "帮我分析这两份材料", "mode": "task"},
            "reply_scope": "owner:20000",
            "staged_attachments": {
                "batch_id": "batch_001",
                "items": [
                    {
                        "filename": s1["filename"],
                        "kind": "file",
                        "mime_type": s1["mime_type"],
                        "byte_size": s1["byte_size"],
                    },
                    {
                        "filename": s2["filename"],
                        "kind": "image",
                        "mime_type": s2["mime_type"],
                        "byte_size": s2["byte_size"],
                    },
                ],
            },
        }
    )
    tid = r["details"]["task_id"]
    assert r["details"]["attached_count"] == 2
    await _wait_bg(plugin)

    assert not (inbox / "_staging" / "batch_001").exists()
    assert (inbox / tid / "季度财报.pdf").read_bytes() == _PDF_BYTES
    assert (inbox / tid / "chart.webp").read_bytes() == _WEBP_BYTES
    sent_prompt = hermes.chats[-1][1]
    assert f"/opt/data/workspace/inbox/{tid}/季度财报.pdf" in sent_prompt
    assert f"/opt/data/workspace/inbox/{tid}/chart.webp" in sent_prompt

    # 3. Close task cleans up inbox/<tid>/.
    await plugin._handle_close_task_action({"arguments": {"task_id": tid}})  # noqa: SLF001
    assert not (inbox / tid).exists()

    # 4. Oneshot task cleans up inbox immediately after completion.
    await plugin._rpc_attachments_stage(  # noqa: SLF001
        {
            "batch_id": "batch_oneshot",
            "filename": "archive.zip",
            "kind": "file",
            "index": 0,
            "blob": _ZIP_BYTES,
        }
    )
    ro = await plugin._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {"goal": "解压看看里面有什么", "mode": "oneshot"},
            "staged_attachments": {"batch_id": "batch_oneshot", "items": []},
        }
    )
    otid = ro["details"]["task_id"]
    await _wait_bg(plugin)
    assert not (inbox / otid).exists()

    # 5. Stale unconsumed staging batch is pruned by TTL.
    await plugin._rpc_attachments_stage(  # noqa: SLF001
        {
            "batch_id": "batch_stale",
            "filename": "stale.txt",
            "kind": "file",
            "index": 0,
            "blob": b"hello world",
        }
    )
    assert (inbox / "_staging" / "batch_stale").exists()
    now_box[0] += 700.0
    removed = plugin.exchange.prune_expired(now=now_box[0], active_task_ids=set())
    assert removed >= 1
    assert not (inbox / "_staging" / "batch_stale").exists()


def test_radar_schedule_computation_and_no_update_parser() -> None:
    # 2026-12-10 is a Thursday (weekday == 3) in Asia/Shanghai.
    base_dt = datetime(2026, 12, 10, 8, 30, 0, tzinfo=RADAR_TZ)
    base_ts = base_dt.timestamp()

    # Interval bounds
    assert validate_schedule("interval", interval_minutes=60) == ("interval", 60, "", None)
    with pytest.raises(ValueError):
        validate_schedule("interval", interval_minutes=30)
    with pytest.raises(ValueError):
        validate_schedule("interval", interval_minutes=20000)
    assert compute_next_run_at("interval", now=base_ts, interval_minutes=90) == base_ts + 5400.0

    # Daily: 09:00 is same day; 08:00 rolls to next day.
    nxt_same = datetime.fromtimestamp(
        compute_next_run_at("daily", now=base_ts, run_time="09:00"), tz=RADAR_TZ
    )
    assert (nxt_same.year, nxt_same.month, nxt_same.day, nxt_same.hour, nxt_same.minute) == (
        2026,
        12,
        10,
        9,
        0,
    )
    nxt_tom = datetime.fromtimestamp(
        compute_next_run_at("daily", now=base_ts, run_time="08:00"), tz=RADAR_TZ
    )
    assert (nxt_tom.year, nxt_tom.month, nxt_tom.day, nxt_tom.hour, nxt_tom.minute) == (
        2026,
        12,
        11,
        8,
        0,
    )

    # Weekly: Monday (0) from Thu Dec 10 -> Mon Dec 14 10:00.
    nxt_mon = datetime.fromtimestamp(
        compute_next_run_at("weekly", now=base_ts, run_time="10:00", weekday=0), tz=RADAR_TZ
    )
    assert nxt_mon.weekday() == 0
    assert (nxt_mon.day, nxt_mon.hour, nxt_mon.minute) == (14, 10, 0)

    # [NO_UPDATE] parser
    assert is_no_update_response("[NO_UPDATE]") is True
    assert is_no_update_response("  `[no_update] 无新论文发布`  ") is True
    assert is_no_update_response("") is True
    assert is_no_update_response("[NO_UPDATE]\n【结论摘要】实际有 2 篇新论文...") is False
    assert is_no_update_response("今天有重要更新，虽然昨天是 [NO_UPDATE]") is False


@pytest.mark.asyncio
async def test_phase2_radar_lifecycle_silent_dedupe_auto_pause_fairness_and_admin_rpcs(
    tmp_path: Path,
) -> None:
    base_ts = datetime(2026, 12, 10, 8, 30, 0, tzinfo=RADAR_TZ).timestamp()
    now_box = [base_ts]
    plugin, hermes, kv, emitted, outbox, _inbox = _make_plugin(
        tmp_path, max_concurrent=2, clock_box=now_box
    )

    # 1. Subscribe via owner_chat action (daily 09:00 Asia/Shanghai).
    sub_res = await plugin._handle_subscribe_topic_action(  # noqa: SLF001
        {
            "arguments": {
                "topic_key": "arxiv-3d",
                "title": "3D几何日报",
                "goal": "追踪 ArXiv 上 3D 相机求解最新论文",
                "schedule_kind": "daily",
                "run_time": "09:00",
                "model_tier": "standard",
            },
            "reply_scope": "onebot:40000",
        }
    )
    assert sub_res["status"] == "done"
    assert STATE_RADAR_KV_KEY in kv
    radar_bytes = json.dumps(kv[STATE_RADAR_KV_KEY], ensure_ascii=False).encode("utf-8")
    assert len(radar_bytes) <= MAX_RADAR_KV_BYTES

    # Admin snapshot includes all required Contract #5 fields.
    snap = await plugin._rpc_tasks_list({})  # noqa: SLF001
    for key in (
        "hermes_online",
        "inflight_runs",
        "max_concurrent_tasks",
        "max_active_tasks",
        "provider",
        "model_tiers",
        "outbox_enabled",
        "inbox_enabled",
        "active_tasks",
        "radar_topics",
        "recent_completed",
    ):
        assert key in snap
    assert snap["outbox_enabled"] is True
    assert snap["inbox_enabled"] is True
    assert len(snap["radar_topics"]) == 1
    assert snap["radar_topics"][0]["reply_scope"] == "onebot:40000"

    # 2. Not due yet at 08:30 -> _tick_radar returns None.
    assert await plugin._tick_radar(now=now_box[0]) is None  # noqa: SLF001

    # Advance to 09:01 -> due! Hermes returns real update + outbox artifact.
    now_box[0] = datetime(2026, 12, 10, 9, 1, 0, tzinfo=RADAR_TZ).timestamp()
    hermes.reply_queue.append("【结论摘要】今日 ArXiv 新增 2 篇关键 3D 相机求解论文。")

    def _write_topic_art(_sid: str, _msg: str) -> None:
        d = outbox / "topic_arxiv-3d" / f"r{plugin.store.run_seq}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "digest.pdf").write_bytes(_PDF_BYTES)

    hermes.on_chat = _write_topic_art
    launched = await plugin._tick_radar(now=now_box[0])  # noqa: SLF001
    assert launched == "arxiv-3d"
    await _wait_bg(plugin)
    hermes.on_chat = None

    assert len(emitted) == 1
    ev = emitted[-1]
    assert ev["event_type"] == "hands_topic_updated"
    assert ev["payload"]["topic_key"] == "arxiv-3d"
    assert ev["payload"]["reply_scope"] == "onebot:40000"
    assert ev["owner_recap"] is False
    assert [a["filename"] for a in ev["payload"]["artifacts"]] == ["digest.pdf"]
    assert plugin.radar.topics["arxiv-3d"].last_status == "updated"
    assert plugin.radar.topics["arxiv-3d"].update_count == 1

    # 3. Next day 09:01: Hermes returns [NO_UPDATE] -> strictly SILENT (zero events emitted!).
    now_box[0] = datetime(2026, 12, 11, 9, 1, 0, tzinfo=RADAR_TZ).timestamp()
    hermes.reply_queue.append("[NO_UPDATE] 今日无新论文")
    assert await plugin._tick_radar(now=now_box[0]) == "arxiv-3d"  # noqa: SLF001
    await _wait_bg(plugin)
    assert len(emitted) == 1  # Still 1!
    assert plugin.radar.topics["arxiv-3d"].last_status == "no_update"
    assert plugin.radar.topics["arxiv-3d"].run_count == 2

    # 4. Content-hash dedupe: identical report with 0 new artifacts -> strictly SILENT!
    now_box[0] = datetime(2026, 12, 12, 9, 1, 0, tzinfo=RADAR_TZ).timestamp()
    hermes.reply_queue.append("【结论摘要】今日 ArXiv 新增 2 篇关键 3D 相机求解论文。")
    assert await plugin._tick_radar(now=now_box[0]) == "arxiv-3d"  # noqa: SLF001
    await _wait_bg(plugin)
    assert len(emitted) == 1  # Deduplicated by content hash!
    assert plugin.radar.topics["arxiv-3d"].last_status == "no_update"

    # 5. Manual hands.run_topic cooldown & admin run_now force bypass.
    r_man1 = await plugin._handle_run_topic_action({"arguments": {"topic_key": "arxiv-3d"}})  # noqa: SLF001
    assert r_man1["status"] == "done"
    await _wait_bg(plugin)
    r_man2 = await plugin._handle_run_topic_action({"arguments": {"topic_key": "arxiv-3d"}})  # noqa: SLF001
    assert r_man2["status"] == "gated_skip"
    assert r_man2["reason"] == "topic_cooldown"

    hermes.reply_queue.append("[NO_UPDATE]")
    r_force = await plugin._rpc_topics_run_now({"topic_key": "arxiv-3d", "force": True})  # noqa: SLF001
    assert r_force["ok"] is True
    assert r_force["queued"] is True
    await _wait_bg(plugin)

    # 6. Module switch OFF pauses radar ticks; interactive task holds reserved slot (fairness).
    await plugin._on_switch(False)  # noqa: SLF001
    now_box[0] = datetime(2026, 12, 15, 9, 1, 0, tzinfo=RADAR_TZ).timestamp()
    assert await plugin._tick_radar(now=now_box[0]) is None  # noqa: SLF001
    await plugin._on_switch(True)  # noqa: SLF001

    plugin._pending_dispatches.add("h_interactive")  # noqa: SLF001
    assert await plugin._tick_radar(now=now_box[0]) is None  # noqa: SLF001
    plugin._pending_dispatches.discard("h_interactive")  # noqa: SLF001

    # 7. 5 consecutive failures trigger auto-pause + emit ONE hands_task_failed alert!
    emitted_before = len(emitted)
    for idx in range(5):
        hermes.reply_queue.append(HermesClientError("hermes_busy", "overloaded"))
        now_box[0] += 86400.0
        assert await plugin._tick_radar(now=now_box[0]) == "arxiv-3d"  # noqa: SLF001
        await _wait_bg(plugin)
        if idx < 4:
            assert plugin.radar.topics["arxiv-3d"].enabled is True
            assert len(emitted) == emitted_before
        else:
            assert plugin.radar.topics["arxiv-3d"].enabled is False
            assert len(emitted) == emitted_before + 1
            assert emitted[-1]["event_type"] == "hands_task_failed"
            assert emitted[-1]["payload"]["auto_paused"] is True

    # 8. Admin RPCs: toggle resume resets failure counter, upsert, list, delete.
    toggled = await plugin._rpc_topics_toggle({"topic_key": "arxiv-3d", "enabled": True})  # noqa: SLF001
    assert toggled["ok"] is True
    assert toggled["topic"]["enabled"] is True
    assert toggled["topic"]["consecutive_failures"] == 0

    upserted = await plugin._rpc_topics_upsert(  # noqa: SLF001
        {
            "topic_key": "py-rel",
            "title": "Python发布",
            "goal": "检查 Python 3.13/3.14 安全更新",
            "schedule_kind": "interval",
            "interval_minutes": 180,
            "model_tier": "fast",
            "reply_scope": "owner:20000",
            "enabled": True,
            "run_immediately": False,
        }
    )
    assert upserted["ok"] is True
    assert upserted["topic"]["topic_key"] == "py-rel"
    listed = await plugin._rpc_topics_list({})  # noqa: SLF001
    assert {t["topic_key"] for t in listed["radar_topics"]} == {"arxiv-3d", "py-rel"}

    # Context.read exposes radar_topics.
    ctx = await plugin._rpc_context_read({"limit": 4})  # noqa: SLF001
    assert "radar_topics" in ctx

    # Reload from KV restores subscriptions cleanly.
    reloaded = TopicRadarStore()
    reloaded.load_from_dict(kv[STATE_RADAR_KV_KEY])
    assert set(reloaded.topics) == {"arxiv-3d", "py-rel"}

    # Unsubscribe pause/delete & admin delete.
    p_res = await plugin._handle_unsubscribe_topic_action(  # noqa: SLF001
        {"arguments": {"topic_key": "py-rel", "action": "pause"}}
    )
    assert p_res["status"] == "done"
    assert plugin.radar.topics["py-rel"].enabled is False

    d_res = await plugin._rpc_topics_delete({"topic_key": "py-rel"})  # noqa: SLF001
    assert d_res == {"ok": True, "deleted": True}
    assert "py-rel" not in plugin.radar.topics


def test_compose_plugins_hands_hardening() -> None:
    text = Path("compose.plugins.yaml").read_text(encoding="utf-8")
    hands_idx = text.index("hakimi-plugin-hands:")
    section = text[hands_idx:]
    assert "mem_limit: 256m" in section
    assert "HANDS_OUTBOX_DIR" in section
    assert "HANDS_INBOX_DIR" in section
    assert "/volume2/docker/hermes" not in section


@pytest.mark.asyncio
async def test_on_connect_reloads_sessions_and_radar_and_resumed_inbox_no_clobber(
    tmp_path: Path,
) -> None:
    now_box = [1_770_000_000.0]
    plugin, _hermes, kv, _emitted, _outbox, inbox = _make_plugin(tmp_path, clock_box=now_box)

    # Pre-seed both KV keys and connect with welcome.enabled=False.
    seed_radar = TopicRadarStore()
    seed_radar.upsert(
        topic_key="seed-topic",
        goal="跟踪新版本动态",
        schedule_kind="interval",
        interval_minutes=120,
        now=now_box[0],
    )
    kv[STATE_KV_KEY] = {"version": 1, "run_seq": 7, "active_tasks": [], "topics": []}
    kv[STATE_RADAR_KV_KEY] = seed_radar.export_dict()

    await plugin._on_connect({"enabled": False})  # noqa: SLF001
    try:
        assert plugin._module_enabled is False  # noqa: SLF001
        assert plugin.store.run_seq == 7
        assert "seed-topic" in plugin.radar.topics
    finally:
        await plugin.stop()

    # Re-create plugin to verify resumed task inbox disambiguation (no clobber).
    plugin2, _hermes2, _kv2, _emitted2, _outbox2, inbox2 = _make_plugin(
        tmp_path / "p2", clock_box=now_box
    )
    await plugin2._rpc_attachments_stage(  # noqa: SLF001
        {
            "batch_id": "b_turn1",
            "filename": "data.csv",
            "kind": "file",
            "index": 0,
            "blob": b"a,b\n1,2\n",
        }
    )
    r1 = await plugin2._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {"goal": "读取第一版CSV", "mode": "task"},
            "staged_attachments": {"batch_id": "b_turn1", "items": []},
        }
    )
    tid = r1["details"]["task_id"]
    await _wait_bg(plugin2)

    await plugin2._rpc_attachments_stage(  # noqa: SLF001
        {
            "batch_id": "b_turn2",
            "filename": "data.csv",
            "kind": "file",
            "index": 0,
            "blob": b"a,b\n3,4\n",
        }
    )
    await plugin2._handle_dispatch_action(  # noqa: SLF001
        {
            "arguments": {"goal": "对比第二版CSV", "resume_task_id": tid},
            "staged_attachments": {"batch_id": "b_turn2", "items": []},
        }
    )
    await _wait_bg(plugin2)
    files_in_task = sorted(p.name for p in (inbox2 / tid).iterdir())
    assert len(files_in_task) == 2
    assert "data.csv" in files_in_task
    assert (inbox2 / tid / "data.csv").read_bytes() == b"a,b\n1,2\n"
    other = [name for name in files_in_task if name != "data.csv"][0]
    assert (inbox2 / tid / other).read_bytes() == b"a,b\n3,4\n"


def test_radar_kv_budget_and_max_topics_guard() -> None:
    store = TopicRadarStore(max_topics=12)
    now = 1_770_000_000.0
    # 12 moderately sized topics fit well under MAX_RADAR_KV_BYTES.
    for i in range(12):
        store.upsert(
            topic_key=f"topic-{i:02d}",
            goal=f"Track public milestone updates for project {i}",
            schedule_kind="interval",
            interval_minutes=120,
            now=now,
        )
    raw_len = len(json.dumps(store.export_dict(), ensure_ascii=False).encode("utf-8"))
    assert raw_len <= MAX_RADAR_KV_BYTES

    # 13th topic rejected.
    with pytest.raises(ValueError, match="max radar topics"):
        store.upsert(
            topic_key="topic-13",
            goal="Overflow topic",
            schedule_kind="interval",
            interval_minutes=120,
            now=now,
        )

    # Oversized UTF-8 goals exceeding KV budget are rejected before corrupting state.
    big_store = TopicRadarStore(max_topics=12)
    hit_budget = False
    for i in range(12):
        try:
            big_store.upsert(
                topic_key=f"big-{i:02d}",
                goal="测" * 780,
                schedule_kind="daily",
                run_time="09:00",
                now=now,
            )
        except ValueError as exc:
            if "KV storage budget" in str(exc):
                hit_budget = True
                break
    assert hit_budget is True


@pytest.mark.asyncio
async def test_bind_staging_cleans_up_on_symlinked_dst_and_topic_limit_rpc_code(
    tmp_path: Path,
) -> None:
    plugin, _hermes, _kv, _emitted, _outbox, inbox = _make_plugin(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    # 1. Symlinked destination task inbox dir fails cleanly without leaking src_fd or staging dir.
    await plugin._rpc_attachments_stage(  # noqa: SLF001
        {
            "batch_id": "batch_symdst",
            "filename": "notes.md",
            "kind": "file",
            "index": 0,
            "blob": b"# safe notes",
        }
    )
    os.symlink(outside, inbox / "h_symtarget")
    bound = plugin.exchange.bind_staging_to_task("batch_symdst", "h_symtarget", now=1_770_000_001.0)
    assert bound == []
    assert not (inbox / "_staging" / "batch_symdst").exists()
    assert list(outside.iterdir()) == []

    # 2. 13th topic via admin RPC maps to `topic_limit_reached`.
    for i in range(12):
        res = await plugin._rpc_topics_upsert(  # noqa: SLF001
            {
                "topic_key": f"radar-{i:02d}",
                "goal": f"Track public updates {i}",
                "schedule_kind": "interval",
                "interval_minutes": 120,
            }
        )
        assert res["ok"] is True

    with pytest.raises(PluginRpcError) as exc_cap:
        await plugin._rpc_topics_upsert(  # noqa: SLF001
            {
                "topic_key": "radar-overflow",
                "goal": "Overflow topic",
                "schedule_kind": "interval",
                "interval_minutes": 120,
            }
        )
    assert exc_cap.value.code == "topic_limit_reached"
