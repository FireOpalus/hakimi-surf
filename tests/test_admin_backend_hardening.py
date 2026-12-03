"""Backend hardening tests for /admin audit fixes (A2/A3, B2-B10, D3) and DB durability."""

from __future__ import annotations

import asyncio
import gzip
import logging
import sqlite3
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.config import Settings
from hakimi.db_backup import DatabaseBackup, decrypt_backup_bytes, verify_encrypted_backup
from hakimi.gateway import FilterConfig
from hakimi.modules.actions import Action, HourlyAction
from hakimi.modules.base import BaseModule
from hakimi.security import Vault
from hakimi.song_admin import _DRIVE_REFRESH_COOLDOWN_SECONDS
from hakimi.store import Store
from hakimi.voice_gateway_admin import VoiceGatewayAdminManager, VoiceGatewayConfigUpdate
from tests.fakes import FakeGateway
from tests.test_admin import TOKEN
from tests.test_voice_gateway_admin import GW_TOKEN, _gw_cfg
from tests.test_wave12_billing_media import _FakeGoogleDriveServer, _write_oauth_json
from voice_gateway.app import create_gateway_app

AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _make_fake_ffmpeg_bins(tmp_path: Path) -> tuple[str, str]:
    bin_dir = tmp_path / "hardening_ffmpeg_shim"
    bin_dir.mkdir(exist_ok=True)
    ffmpeg_path = bin_dir / "ffmpeg"
    ffprobe_path = bin_dir / "ffprobe"
    ffmpeg_path.write_text(
        "\n".join(
            [
                "#!" + sys.executable,
                "import hashlib, json, sys",
                "from pathlib import Path",
                "args = sys.argv[1:]",
                "in_file = ''",
                "dur = '12'",
                "for idx, a in enumerate(args):",
                "    if a == '-i' and idx + 1 < len(args): in_file = args[idx + 1]",
                "    elif a == '-t' and idx + 1 < len(args): dur = args[idx + 1]",
                "raw = Path(in_file).read_bytes()",
                "digest = hashlib.sha256(raw).digest()",
                "hdr = b'ID3\\x03\\x00\\x00\\x00\\x00\\x00\\x00\\xff\\xfb\\x90\\x00'",
                "Path(args[-1]).write_bytes(hdr + digest + json.dumps({'t': dur}).encode())",
            ]
        ),
        encoding="utf-8",
    )
    ffprobe_path.write_text(
        "\n".join(
            [
                "#!" + sys.executable,
                "print('12.0')",
            ]
        ),
        encoding="utf-8",
    )
    ffmpeg_path.chmod(0o755)
    ffprobe_path.chmod(0o755)
    return str(ffmpeg_path), str(ffprobe_path)


def _admin_settings(settings: Settings, tmp_path: Path, **overrides) -> Settings:
    return settings.model_copy(
        update={
            "data_dir": tmp_path / "data",
            "admin_token": SecretStr(TOKEN),
            **overrides,
        }
    )


# ---------------------------------------------------------------------------
# 1. A3: Voice gateway partial merge preserves unsubmitted fields
# ---------------------------------------------------------------------------


async def test_voice_gateway_partial_merge_preserves_non_ui_fields(settings, tmp_path: Path):
    base_cfg = _gw_cfg()
    from dataclasses import replace

    custom_env_cfg = replace(
        base_cfg,
        tts_gain=3.5,
        tts_format="wav",
        fish_asr_model="fish-asr-custom-v2",
        breezeblue_speaker_boost=True,
    )
    gw_app = create_gateway_app(custom_env_cfg)
    s = _admin_settings(
        settings,
        tmp_path,
        voice_gateway_url="http://hakimi-voice-gateway:12145",
        voice_gateway_token=SecretStr(GW_TOKEN),
    )
    store = Store(s)
    await store.open()

    async def _dispatch(request: httpx.Request) -> httpx.Response:
        transport = httpx.ASGITransport(app=gw_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://hakimi-voice-gateway:12145"
        ) as client:
            return await client.request(
                request.method,
                request.url.raw_path.decode("ascii"),
                headers=dict(request.headers),
                content=request.content,
            )

    try:
        async with (
            gw_app.router.lifespan_context(gw_app),
            httpx.AsyncClient(transport=httpx.MockTransport(_dispatch)) as bridge_http,
        ):
            mgr = VoiceGatewayAdminManager(s, store, http=bridge_http)
            # First partial update omits tts_gain/tts_format/fish_asr_model/breezeblue_speaker_boost
            r1 = await mgr.update(
                VoiceGatewayConfigUpdate.model_validate(
                    {
                        "stt_provider": "fish",
                        "tts_provider": "breezeblue",
                        "fish_api_key": "fish-secret-a3-1111",
                        "breezeblue_api_key": "brz-secret-a3-2222",
                        "breezeblue_voice_id": "voc_1",
                    }
                )
            )
            assert r1["gateway"]["tts_gain"] == 3.5
            assert r1["gateway"]["tts_format"] == "wav"
            assert r1["gateway"]["fish"]["asr_model"] == "fish-asr-custom-v2"
            assert r1["gateway"]["breezeblue"]["speaker_boost"] is True

            # Explicit override sets custom values
            r2 = await mgr.update(
                VoiceGatewayConfigUpdate.model_validate(
                    {
                        "stt_provider": "fish",
                        "tts_provider": "breezeblue",
                        "breezeblue_voice_id": "voc_1",
                        "tts_gain": -2.5,
                        "tts_format": "wav",
                        "fish_asr_model": "override-asr-v3",
                        "breezeblue_speaker_boost": False,
                    }
                )
            )
            assert r2["gateway"]["tts_gain"] == -2.5
            assert r2["gateway"]["fish"]["asr_model"] == "override-asr-v3"
            assert r2["gateway"]["breezeblue"]["speaker_boost"] is False

            # Subsequent UI save omits those fields -> must keep overridden values & vaulted keys
            r3 = await mgr.update(
                VoiceGatewayConfigUpdate.model_validate(
                    {
                        "stt_provider": "fish",
                        "tts_provider": "breezeblue",
                        "breezeblue_voice_id": "voc_1",
                        "breezeblue_instructions": "更活泼一点",
                    }
                )
            )
            assert r3["gateway"]["tts_gain"] == -2.5
            assert r3["gateway"]["tts_format"] == "wav"
            assert r3["gateway"]["fish"]["asr_model"] == "override-asr-v3"
            assert r3["gateway"]["breezeblue"]["speaker_boost"] is False
            assert r3["saved_keys"]["breezeblue"] is True
            assert gw_app.state.config.breezeblue_api_key == "brz-secret-a3-2222"
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 2. A2 & B4: life/overview social_schedule, read-only GET, sensor timeout,
#    concurrent next_slot_at, and read-only GET /moderation
# ---------------------------------------------------------------------------


async def test_life_overview_social_schedule_readonly_sensor_timeout_and_concurrent_slots(
    settings, tmp_path: Path, monkeypatch
):
    s = _admin_settings(settings, tmp_path, proactive_dm_enabled=False)
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service

        # Spy on ws.experience.advance: GET /life and GET /life/overview MUST NOT call it
        advance_calls = 0
        orig_advance = svc.world_state.experience.advance

        async def _spy_advance(now):
            nonlocal advance_calls
            advance_calls += 1
            return await orig_advance(now)

        monkeypatch.setattr(svc.world_state.experience, "advance", _spy_advance)
        monkeypatch.setattr("hakimi.life_world_admin.SENSOR_TIMEOUT_SECONDS", 0.05)

        class _SlowSensorMod(BaseModule):
            module_id = "slow_sensor_test"
            display_name = "Slow"

            async def _raw_sensor_summary(self) -> str:
                return ""

            async def get_sensor_summary(self) -> str:
                await asyncio.sleep(5.0)
                return "never"

        class _BrokenSensorMod(BaseModule):
            module_id = "broken_sensor_test"
            display_name = "Broken"

            async def _raw_sensor_summary(self) -> str:
                return ""

            async def get_sensor_summary(self) -> str:
                raise RuntimeError("sensor_boom_secret")

        class _FastSensorMod(BaseModule):
            module_id = "fast_sensor_test"
            display_name = "Fast"

            async def _raw_sensor_summary(self) -> str:
                return "healthy_sensor_ok"

            async def get_sensor_summary(self) -> str:
                return "healthy_sensor_ok"

        for mod in (_SlowSensorMod(s), _BrokenSensorMod(s), _FastSensorMod(s)):
            svc.modules.register(mod)

        # Verify next_slot_at runs concurrently via asyncio.gather (barrier across 2 slots)
        slot_mod_a = _FastSensorMod(s)
        slot_mod_a.module_id = "slot_conc_a"
        slot_mod_b = _FastSensorMod(s)
        slot_mod_b.module_id = "slot_conc_b"
        slot_mod_a.actions = lambda: (
            Action(name="slot.a", description="A", run=AsyncMock(), origins=frozenset({"timer"})),
        )
        slot_mod_b.actions = lambda: (
            Action(name="slot.b", description="B", run=AsyncMock(), origins=frozenset({"timer"})),
        )
        slot_mod_a.schedules = lambda: (HourlyAction(name="slot.a", label="A"),)
        slot_mod_b.schedules = lambda: (HourlyAction(name="slot.b", label="B"),)
        svc.modules.register(slot_mod_a)
        svc.modules.register(slot_mod_b)

        entered = 0
        both_in = asyncio.Event()
        orig_next_slot = svc.life_engine.next_slot_at

        async def _barrier_next_slot(module, slot, now):
            nonlocal entered
            if module.module_id in {"slot_conc_a", "slot_conc_b"}:
                entered += 1
                if entered >= 2:
                    both_in.set()
                await asyncio.wait_for(both_in.wait(), timeout=1.0)
                return now + (60.0 if module.module_id == "slot_conc_a" else 120.0)
            return await orig_next_slot(module, slot, now)

        monkeypatch.setattr(svc.life_engine, "next_slot_at", _barrier_next_slot)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            ov = await client.get("/admin/api/life/overview")
            assert ov.status_code == 200
            data = ov.json()
            assert advance_calls == 0
            assert both_in.is_set()
            assert data["social_schedule"]["owner_delivery_enabled"] is False
            assert data["social_schedule"]["group_cooldown_seconds"] == 1500
            assert data["observation"]["next_action"]["action"] == "slot.a"

            # Full GET /life with slow & broken sensors must still return fast and keep healthy one
            full = await client.get("/admin/api/life")
            assert full.status_code == 200
            assert advance_calls == 0
            by_id = {
                m["module_id"]: m["sensor_summary"] for m in full.json()["world_state"]["modules"]
            }
            assert by_id["slow_sensor_test"] == ""
            assert by_id["broken_sensor_test"] == ""
            assert by_id["fast_sensor_test"] == "healthy_sensor_ok"

            # Updating social_presence schedule updates social_schedule in overview
            upd = await client.put(
                "/admin/api/life/modules/social_presence/schedule",
                json={"owner_delivery_enabled": True, "group_cooldown_seconds": 2400},
            )
            assert upd.status_code == 200
            ov2 = (await client.get("/admin/api/life/overview")).json()
            assert ov2["social_schedule"]["owner_delivery_enabled"] is True
            assert ov2["social_schedule"]["group_cooldown_seconds"] == 2400


async def test_moderation_get_is_strictly_readonly_and_filters_expired(
    settings, tmp_path: Path, message, monkeypatch
):
    s = _admin_settings(settings, tmp_path, owner_qq_id="20000")
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
    now = [1_800_000_000.0]

    async with app.router.lifespan_context(app):
        svc = app.state.service
        svc.moderation.clock = lambda: now[0]
        offender = message.model_copy(
            update={"user_id": "30000", "kind": "group", "conversation_id": "40000"}
        )
        for i in range(3):
            await svc.moderation.record_strike(
                offender.model_copy(update={"event_id": f"ev-{i}"}), "prompt_injection"
            )
        # Expire proposal (>48h)
        now[0] += 200_000.0

        writes: list[str] = []
        orig_exec = svc.store.db.execute

        def _spy_exec(sql, *args, **kwargs):
            if any(
                tok in sql.upper() for tok in ("BEGIN IMMEDIATE", "UPDATE ", "DELETE ", "INSERT ")
            ):
                writes.append(sql)
            return orig_exec(sql, *args, **kwargs)

        monkeypatch.setattr(svc.store.db, "execute", _spy_exec)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            resp = await client.get("/admin/api/moderation")
            assert resp.status_code == 200
            assert not writes
            props = resp.json()["proposals"]
            assert len(props) == 1 and props[0]["status"] == "expired"

            # Advance past 8 days -> filtered out read-only without DB write
            now[0] += 9 * 86400.0
            resp2 = await client.get("/admin/api/moderation")
            assert resp2.status_code == 200
            assert not writes
            assert resp2.json()["proposals"] == []


# ---------------------------------------------------------------------------
# 3. B8: GET /admin/api/system-modules isolates per-module failures
# ---------------------------------------------------------------------------


async def test_system_modules_isolates_single_module_exception(
    settings, tmp_path: Path, monkeypatch
):
    s = _admin_settings(settings, tmp_path)
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service
        target_id = next(iter(svc.modules.systems))
        target_mod = svc.modules.systems[target_id]

        async def _boom():
            raise RuntimeError("secret-internal-failure-xyz")

        monkeypatch.setattr(target_mod, "status", _boom)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            resp = await client.get("/admin/api/system-modules")
            assert resp.status_code == 200
            assert "secret-internal-failure-xyz" not in resp.text
            items = resp.json()
            assert len(items) == len(svc.modules.systems)
            by_id = {item["id"]: item["status"] for item in items}
            assert by_id[target_id] == {"state": "error", "detail": "状态读取失败"}
            healthy = [st for mid, st in by_id.items() if mid != target_id]
            assert healthy and all(st.get("state") != "error" for st in healthy)


# ---------------------------------------------------------------------------
# 4. B3: GET /admin/api/sessions does not fold/write and offloads via to_thread
# ---------------------------------------------------------------------------


async def test_sessions_get_is_readonly_skips_fold_and_uses_to_thread(
    settings, tmp_path: Path, message, monkeypatch
):
    s = _admin_settings(settings, tmp_path)
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service
        msg = message.model_copy(
            update={"kind": "group", "conversation_id": "40000", "user_id": "30000"}
        )
        for i in range(4):
            await svc.sessions.remember(msg, f"长消息内容 {i} " * 20, f"回复内容 {i} " * 20)
        # Drop threshold below seeded history size so any _fold_history call would mutate DB.
        svc.s.history_high_tokens = 20

        # Register a second session whose sqlite file does NOT exist on disk
        phantom = message.model_copy(
            update={"kind": "group", "conversation_id": "49999", "user_id": "30000"}
        )
        await svc.store.runtime.register(phantom)
        phantom_path = svc.sessions.path(phantom)
        assert not phantom_path.exists()

        fold_calls = 0

        async def _forbid_fold(*args, **kwargs):
            nonlocal fold_calls
            fold_calls += 1
            raise AssertionError("_fold_history must never run during GET /sessions")

        monkeypatch.setattr(svc.sessions, "_fold_history", _forbid_fold)

        to_thread_funcs: list[str] = []
        orig_to_thread = asyncio.to_thread

        async def _spy_to_thread(func, /, *args, **kwargs):
            to_thread_funcs.append(getattr(func, "__name__", str(func)))
            return await orig_to_thread(func, *args, **kwargs)

        monkeypatch.setattr("hakimi.runtime_state.asyncio.to_thread", _spy_to_thread)
        monkeypatch.setattr("hakimi.session_manager.asyncio.to_thread", _spy_to_thread)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            resp = await client.get("/admin/api/sessions")
            assert resp.status_code == 200
            rows = resp.json()
            assert len(rows) == 2
            assert fold_calls == 0
            assert not phantom_path.exists()
            assert "_decode" in to_thread_funcs
            assert "_admin_list_summary_sync" in to_thread_funcs
            by_conv = {r["conversation_id"]: r for r in rows}
            assert by_conv["40000"]["recent_count"] == 8
            assert by_conv["49999"]["recent_count"] == 0


# ---------------------------------------------------------------------------
# 5. B5 & D3: decision_audit releases store.lock for decryption, batches IN (...)
#    and FilterConfig accepts 24-digit Telegram group IDs
# ---------------------------------------------------------------------------


async def test_decision_audit_releases_lock_and_batches_queries_and_tg_24_digits(
    settings, tmp_path: Path, message, monkeypatch
):
    # D3: 24-digit telegram ID valid, 25-digit rejected
    cfg_ok = FilterConfig(group_activity={"telegram:-100123456789012345678901": "active"})
    assert cfg_ok.group_activity["telegram:-100123456789012345678901"] == "active"
    with pytest.raises(ValueError):
        FilterConfig(group_activity={"telegram:-1001234567890123456789012": "active"})

    # B5: decision_audit lock release + batch IN queries
    s = _admin_settings(settings, tmp_path)
    store = Store(s)
    await store.open()
    try:
        filters = store.runtime.filters
        await filters.initialize()

        msg = message.model_copy(
            update={"kind": "group", "conversation_id": "40000", "user_id": "30000"}
        )
        # Seed 4 audit records with job_ids in different states
        for idx, job_id in enumerate(
            ("job-outbox-pending", "job-outbox-sent", "job-done", "job-failed")
        ):
            await filters.record(
                msg,
                {"current_message": f"hello {idx}"},
                {"result": "chat", "reason": "ok", "answers": {}},
                "production",
                audit_id=f"audit-{idx}",
                job_id=job_id,
            )

        async with store.transaction():
            await store.db.execute(
                "INSERT INTO outbox(id,payload,status,created,expires) VALUES (?,?,?,?,?)",
                ("job-outbox-pending", b"x", "pending", 1.0, 9e9),
            )
            await store.db.execute(
                "INSERT INTO outbox(id,payload,status,created,expires) VALUES (?,?,?,?,?)",
                ("job-outbox-sent", b"x", "sent", 1.0, 9e9),
            )
            await store.db.execute(
                "INSERT INTO jobs(id,scope,subject,kind,payload,status,created,expires) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("job-done", "sc", "su", "qq.reply", b"x", "done", 1.0, 9e9),
            )
            await store.db.execute(
                "INSERT INTO jobs(id,scope,subject,kind,payload,status,created,expires) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("job-failed", "sc", "su", "qq.reply", b"x", "failed", 1.0, 9e9),
            )

        lock_held_during_open: list[bool] = []
        orig_open = store.vault.open

        def _spy_open(ctx, token):
            if ctx.startswith("decision-audit:"):
                lock_held_during_open.append(store.lock.locked())
            return orig_open(ctx, token)

        monkeypatch.setattr(store.vault, "open", _spy_open)

        seen_sqls: list[str] = []
        orig_all = store.all

        async def _spy_all(sql, args=()):
            seen_sqls.append(sql)
            return await orig_all(sql, args)

        monkeypatch.setattr(store, "all", _spy_all)

        items = await filters.recent_audit(limit=10)
        assert len(items) == 4
        assert lock_held_during_open and not any(lock_held_during_open)
        assert any("FROM outbox WHERE id IN (" in q for q in seen_sqls)
        assert any("FROM jobs WHERE id IN (" in q for q in seen_sqls)
        statuses = {it["execution_status"] for it in items}
        assert statuses == {"queued", "sent", "no_reply", "failed"}
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 6. B6 & B7: Song streaming upload + temp cleanup, fetch-to-inbox lock split,
#    refresh cooldown, and song/colab rate limiting
# ---------------------------------------------------------------------------


async def test_song_streaming_upload_cleanup_fetch_lock_cooldown_and_rate_limits(
    settings, tmp_path: Path, monkeypatch
):
    fake_ffmpeg_bins = _make_fake_ffmpeg_bins(tmp_path)
    oauth = _write_oauth_json(tmp_path / "roaming-oauth.json")
    s = _admin_settings(settings, tmp_path, song_drive_oauth_file=oauth)
    srv = _FakeGoogleDriveServer()
    srv.add_file("inbox_1", name="track1.m4a", parent_id=srv.inbox_id, data=b"M4A_1")
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    created_tmpdirs: list[Path] = []
    import tempfile

    orig_mkdtemp = tempfile.mkdtemp

    def _spy_mkdtemp(*args, **kwargs):
        d = orig_mkdtemp(*args, **kwargs)
        if kwargs.get("prefix") == "hakimi-song-upload-":
            created_tmpdirs.append(Path(d))
        return d

    monkeypatch.setattr("hakimi.admin_common.tempfile.mkdtemp", _spy_mkdtemp)

    async with srv.client() as mock_http, app.router.lifespan_context(app):
        svc = app.state.service
        svc.songs.ffmpeg_bin, svc.songs.ffprobe_bin = fake_ffmpeg_bins
        svc.songs.drive._injected_http = mock_http

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            # 1. Streaming /songs/upload (including audio/x-flac MIME) cleans up temp dir
            wav = b"RIFF\x24\x00\x00\x00WAVEfmt STREAM_AUDIO_BYTES_123456"
            up = await client.post(
                "/admin/api/songs/upload",
                content=wav,
                headers={
                    "Content-Type": "audio/x-flac",
                    "X-Song-Title": quote("流式上传曲"),
                    "X-Song-Filename": "stream.flac",
                },
            )
            assert up.status_code == 200, up.text
            assert len(created_tmpdirs) == 1
            assert not created_tmpdirs[0].exists()

            # Oversized stream (> max_bytes mid-stream) returns 413 and still cleans up temp dir
            monkeypatch.setattr("hakimi.song_admin.MAX_SONG_UPLOAD_BYTES", 64)
            big = await client.post(
                "/admin/api/songs/upload",
                content=b"A" * 128,
                headers={
                    "Content-Type": "audio/mpeg",
                    "X-Song-Title": quote("超大曲"),
                },
            )
            assert big.status_code == 413
            assert all(not p.exists() for p in created_tmpdirs)

            # 2. Drive force-refresh mild cooldown: 1st manual refresh hits Drive,
            # immediate burst serves cached 200 with 0 extra Drive calls, after cooldown hits again
            mono = [5000.0]
            monkeypatch.setattr("hakimi.song_admin.time.monotonic", lambda: mono[0])
            assert (await client.get("/admin/api/songs/inbox")).status_code == 200
            base_reqs = len(srv.requests)
            assert (await client.post("/admin/api/songs/inbox/refresh")).status_code == 200
            after_first = len(srv.requests)
            assert after_first > base_reqs

            for _ in range(4):
                assert (
                    await client.get("/admin/api/songs/inbox", headers={"X-Force-Refresh": "1"})
                ).status_code == 200
                assert (await client.post("/admin/api/songs/inbox/refresh")).status_code == 200
            assert len(srv.requests) == after_first

            mono[0] += _DRIVE_REFRESH_COOLDOWN_SECONDS + 0.2
            assert (await client.post("/admin/api/songs/inbox/refresh")).status_code == 200
            assert len(srv.requests) > after_first

            # 3. /fetch-to-inbox does NOT hold domain_lock("songs") during network download
            dl_started = asyncio.Event()
            dl_release = asyncio.Event()

            async def _slow_fetch(*args, **kwargs):
                dl_started.set()
                await dl_release.wait()
                return (
                    b"ID3FETCHED_AUDIO",
                    "fetched.m4a",
                    "audio/mp4",
                    "bilibili_public",
                    {"title": "测试源", "uploader": "UP", "duration_sec": 120.0},
                )

            monkeypatch.setattr(svc.songs, "_fetch_remote_song_source", _slow_fetch)
            fetch_task = asyncio.create_task(
                client.post(
                    "/admin/api/songs/fetch-to-inbox",
                    json={"query": "晴天", "title": "晴天"},
                )
            )
            await asyncio.wait_for(dl_started.wait(), timeout=2.0)
            # While network download is in-flight, domain_lock("songs") must NOT be locked!
            evict_resp = await asyncio.wait_for(
                client.post("/admin/api/songs/cache/evict"), timeout=1.0
            )
            assert evict_resp.status_code == 200
            dl_release.set()
            fetch_resp = await fetch_task
            assert fetch_resp.status_code == 200, fetch_resp.text

            # 4. Rate limit /search-sources (invalid inputs don't consume quota; 6th -> 429)
            monkeypatch.setattr(
                svc.songs,
                "search_remote_sources",
                AsyncMock(return_value={"provider_used": "test", "candidates": []}),
            )
            for _ in range(3):
                assert (
                    await client.post("/admin/api/songs/search-sources", json={"query": "   "})
                ).status_code == 400
            for _ in range(5):
                assert (
                    await client.post("/admin/api/songs/search-sources", json={"query": "晴天"})
                ).status_code == 200
            assert (
                await client.post("/admin/api/songs/search-sources", json={"query": "晴天"})
            ).status_code == 429

            # 5. Rate limit /fetch-to-inbox (1 used above; 4 more -> 200, 6th -> 429)
            for _ in range(4):
                r_f = await client.post(
                    "/admin/api/songs/fetch-to-inbox",
                    json={"query": "晴天", "title": "晴天"},
                )
                assert r_f.status_code == 200
            assert (
                await client.post(
                    "/admin/api/songs/fetch-to-inbox",
                    json={"query": "晴天", "title": "晴天"},
                )
            ).status_code == 429

            # 6. Rate limiting on /learn (invalid does not consume; 5 valid -> 200, 6th -> 429)
            monkeypatch.setattr(svc.songs, "_compute_configured", lambda: True)
            monkeypatch.setattr(
                svc.songs,
                "request_learn_song",
                AsyncMock(return_value={"id": "j1", "status": "queued", "engine": "dual"}),
            )
            assert (
                await client.post(
                    "/admin/api/songs/learn",
                    json={"title": "晴天", "auto_search": False},
                )
            ).status_code == 400
            for idx in range(5):
                r_l = await client.post(
                    "/admin/api/songs/learn",
                    json={
                        "title": f"限流测试曲{idx}",
                        "inbox_filename": "demo.flac",
                        "auto_search": False,
                    },
                )
                assert r_l.status_code == 200, r_l.text
            assert (
                await client.post(
                    "/admin/api/songs/learn",
                    json={
                        "title": "限流测试曲超限",
                        "inbox_filename": "demo.flac",
                        "auto_search": False,
                    },
                )
            ).status_code == 429


async def test_colab_jobs_rate_limit_independent_of_invalid_inputs(
    settings, tmp_path: Path, monkeypatch
):
    s = _admin_settings(
        settings,
        tmp_path,
        colab_worker_url="http://127.0.0.1:12146",
        colab_worker_token=SecretStr("colab-secret-token-1234567890123456"),
    )
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        hub = app.state.service.colab_compute
        monkeypatch.setattr(hub, "configured", lambda: True)
        hub.register_job_type(
            "demo_job",
            validator=lambda p: dict(p),
            default_gpu="L4",
            fallback_gpus=("T4",),
            allowed_gpus=("L4", "T4"),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            # Invalid calls must not burn costly quota
            for _ in range(6):
                assert (
                    await client.post(
                        "/admin/api/colab/jobs",
                        json={"job_type": "demo_job", "payload": {}, "gpu": "G4"},
                    )
                ).status_code == 400
            for _ in range(5):
                r = await client.post(
                    "/admin/api/colab/jobs",
                    json={"job_type": "demo_job", "payload": {"k": 1}},
                )
                assert r.status_code == 200, r.text
            r6 = await client.post(
                "/admin/api/colab/jobs",
                json={"job_type": "demo_job", "payload": {"k": 2}},
            )
            assert r6.status_code == 429
            assert r6.json()["detail"] == "admin_action_rate_limited"


# ---------------------------------------------------------------------------
# 7. B9 & B10: costly() order, 404 details, sanitized 500 log, auth failure
#    runtime.event, and narrowed module.admin_status(request)
# ---------------------------------------------------------------------------


async def test_costly_order_404_details_500_log_auth_event_and_sanitized_module_request(
    settings, tmp_path: Path, monkeypatch, caplog
):
    s = _admin_settings(settings, tmp_path)
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service

        # Register spy module to inspect request passed to module.admin_status()
        observed_req: dict[str, object] = {}

        class _SpyModule(BaseModule):
            module_id = "spy_req_mod"
            display_name = "Spy"

            async def _raw_sensor_summary(self) -> str:
                return ""

            def admin_status(self, request):
                observed_req["headers"] = dict(getattr(request, "headers", {}))
                observed_req["has_service"] = (
                    getattr(getattr(getattr(request, "app", None), "state", None), "service", None)
                    is svc
                )
                observed_req["has_admin_auth"] = hasattr(
                    getattr(getattr(request, "app", None), "state", None), "admin_auth"
                )
                return {"ok": True}

        svc.modules.register(_SpyModule(s))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            # 1. Auth failure emits counting runtime.event without leaking wrong token
            bad_tok = "wrong-super-secret-token-99999"
            r_unauth = await client.get(
                "/admin/api/dashboard", headers={"Authorization": f"Bearer {bad_tok}"}
            )
            assert r_unauth.status_code == 401
            logs_resp = await client.get("/admin/api/logs")
            assert logs_resp.status_code == 200
            assert any(item["code"] == "admin_auth_failed" for item in logs_resp.json())
            assert bad_tok not in logs_resp.text

            # 2. Invalid params & locked action_lock do NOT consume costly() quota
            assert len(app.state.admin_auth.actions) == 0
            r_404_act = await client.post("/admin/api/actions/nonexistent")
            assert r_404_act.status_code == 404
            assert r_404_act.json()["detail"] == "unknown_admin_action"

            r_404_sub = await client.delete("/admin/api/subscriptions/weird/123")
            assert r_404_sub.status_code == 404
            assert r_404_sub.json()["detail"] == "unknown_subscription_kind"

            r_404_sess = await client.post("/admin/api/sessions/not-hex/memory/push")
            assert r_404_sess.status_code == 404
            assert r_404_sess.json()["detail"] == "session_not_found"

            async with app.state.admin_action_lock:
                r_busy = await client.post("/admin/api/life/plan")
                assert r_busy.status_code == 409
                assert r_busy.json()["detail"] == "admin_action_busy"
            assert len(app.state.admin_auth.actions) == 0

            # 3. module.admin_status() receives header-free narrowed request (no Authorization)
            r_mod = await client.get("/admin/api/life/modules/spy_req_mod")
            assert r_mod.status_code == 200
            assert observed_req["headers"] == {}
            assert observed_req["has_service"] is True
            assert observed_req["has_admin_auth"] is False

            # qq_social.admin_status() remains 100% compatible
            r_qq = await client.get("/admin/api/life/modules/qq_social")
            assert r_qq.status_code == 200
            assert "onebot" in r_qq.json()["status"]

            # 4. Unhandled exception returns 500 + logs sanitized route template & exc class only
            async def _crash(*args, **kwargs):
                raise ValueError("LEAKED_BODY_SECRET_4242")

            monkeypatch.setattr(svc.store, "recent_diary_sync_rows", _crash)
            with caplog.at_level(logging.WARNING, logger="hakimi"):
                r_500 = await client.get("/admin/api/diaries")
            assert r_500.status_code == 500
            assert r_500.json()["detail"] == "admin_action_failed"
            assert "LEAKED_BODY_SECRET_4242" not in caplog.text
            assert any(
                "event=admin_unhandled_exception" in rec.getMessage()
                and "route=/admin/api/diaries" in rec.getMessage()
                and "exc=ValueError" in rec.getMessage()
                for rec in caplog.records
            )


# ---------------------------------------------------------------------------
# 8. B2: Config change audit history, rollback, pruning (50), secret redaction
# ---------------------------------------------------------------------------


async def test_config_history_audit_rollback_pruning_and_no_secret_leak(settings, tmp_path: Path):
    s = _admin_settings(settings, tmp_path)
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers=AUTH_HEADERS,
        ) as client:
            # Invalid key / history_id rejected with 400
            assert (await client.get("/admin/api/config-history/bad..key")).status_code == 400
            assert (
                await client.post("/admin/api/config-history/filters/rollback/abc")
            ).status_code == 400
            assert (
                await client.post("/admin/api/config-history/filters/rollback/999999")
            ).status_code == 404

            # Save filter v1 then v2
            r1 = await client.put(
                "/admin/api/filter",
                json={
                    "injection_threshold": 0.78,
                    "unsafe_threshold": 0.80,
                    "reply_threshold": 0.51,
                    "owner_injection_threshold": 0.90,
                    "owner_unsafe_threshold": 0.90,
                },
            )
            assert r1.status_code == 200
            r2 = await client.put(
                "/admin/api/filter",
                json={
                    "injection_threshold": 0.78,
                    "unsafe_threshold": 0.80,
                    "reply_threshold": 0.66,
                    "owner_injection_threshold": 0.90,
                    "owner_unsafe_threshold": 0.90,
                },
            )
            assert r2.status_code == 200

            hist = (await client.get("/admin/api/config-history/filters")).json()
            assert hist["key"] == "filters"
            assert len(hist["items"]) == 2
            latest, first = hist["items"][0], hist["items"][1]
            assert set(latest.keys()) == {"id", "at", "route", "method", "changed_keys"}
            assert latest["route"] == "/admin/api/filter"
            assert latest["method"] == "PUT"
            assert latest["changed_keys"] == ["reply_threshold"]

            # Rollback latest (v2 -> v1)
            rb1 = await client.post(f"/admin/api/config-history/filters/rollback/{latest['id']}")
            assert rb1.status_code == 200, rb1.text
            rb1_data = rb1.json()
            assert rb1_data["status"] == "rolled_back"
            assert rb1_data["restored_deleted"] is False
            assert (await client.get("/admin/api/filter")).json()["config"][
                "reply_threshold"
            ] == 0.51

            # Rollback first (v1 -> deleted / env default)
            rb2 = await client.post(f"/admin/api/config-history/filters/rollback/{first['id']}")
            assert rb2.status_code == 200, rb2.text
            assert rb2.json()["restored_deleted"] is True
            f_after = (await client.get("/admin/api/filter")).json()
            assert f_after["source"] == "env"

            # Secret redaction in DB + GET history
            secret_val = "sk-never-plaintext-in-history-998877"
            await svc.store.runtime.save_config(
                "secret_test_cfg", {"api_key": secret_val, "mode": "a"}
            )
            raw_row = await svc.store.one(
                "SELECT before_sealed, after_sealed, changed_keys "
                "FROM admin_config_history WHERE key='secret_test_cfg' ORDER BY id DESC LIMIT 1"
            )
            assert raw_row is not None
            assert secret_val not in str(raw_row["after_sealed"] or "")
            assert secret_val not in str(raw_row["changed_keys"] or "")
            hist_sec = await client.get("/admin/api/config-history/secret_test_cfg")
            assert hist_sec.status_code == 200
            assert secret_val not in hist_sec.text
            assert hist_sec.json()["items"][0]["changed_keys"] == ["api_key", "mode"]

            # Auto-prune keeps last 50 rows per key
            for i in range(55):
                await svc.store.runtime.save_config("prune_test_cfg", {"step": i})
            count_row = await svc.store.one(
                "SELECT COUNT(*) FROM admin_config_history WHERE key='prune_test_cfg'"
            )
            assert count_row[0] == 50


# ---------------------------------------------------------------------------
# 9. SQLite Durable: Legacy DB automatic migration + Backup & Restore
# ---------------------------------------------------------------------------


@pytest.mark.sqlite_durable
async def test_admin_config_history_legacy_migration_and_backup_restore(
    settings: Settings, tmp_path: Path
):
    data_dir = tmp_path / "durable_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    s = settings.model_copy(update={"data_dir": data_dir, "admin_token": SecretStr(TOKEN)})
    db_path = data_dir / "hakimi.sqlite3"
    vault = Vault(s.encryption_key.get_secret_value())

    # 1. Seed a genuine legacy SQLite DB (has admin_config, NO admin_config_history table)
    legacy_conn = sqlite3.connect(db_path)
    try:
        legacy_conn.execute(
            "CREATE TABLE admin_config (key TEXT PRIMARY KEY, payload BLOB NOT NULL)"
        )
        legacy_conn.execute(
            "INSERT INTO admin_config VALUES (?, ?)",
            (
                "filters",
                vault.seal(
                    "admin:filters",
                    {
                        "injection_threshold": 0.77,
                        "unsafe_threshold": 0.81,
                        "reply_threshold": 0.49,
                        "owner_injection_threshold": 0.90,
                        "owner_unsafe_threshold": 0.90,
                        "group_activity": {},
                    },
                ),
            ),
        )
        legacy_conn.commit()
    finally:
        legacy_conn.close()

    # 2. Open via Store.open() -> lossless migration creates admin_config_history & keeps legacy row
    store = Store(s)
    await store.open()
    try:
        tbl = await store.one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='admin_config_history'"
        )
        assert tbl is not None
        assert store.runtime.filters.overridden is True
        assert store.runtime.filters.config.reply_threshold == 0.49

        # Mutate config so encrypted history row captures legacy value in before_sealed
        await store.runtime.filters.set_config(
            FilterConfig(
                injection_threshold=0.77,
                unsafe_threshold=0.81,
                reply_threshold=0.61,
                owner_injection_threshold=0.90,
                owner_unsafe_threshold=0.90,
            )
        )
        hist = await store.runtime.list_config_history("filters")
        assert len(hist) == 1
        assert hist[0]["changed_keys"] == ["reply_threshold"]

        # 3. Create encrypted backup & verify integrity
        backup = DatabaseBackup(s, store, drive=None)
        res = await backup.snapshot_once(now=1_800_000_000.0, upload_drive=False)
        enc_path = Path(res["path"])
        assert await asyncio.to_thread(enc_path.is_file)
        enc_key = s.encryption_key.get_secret_value()
        verify_res = await asyncio.to_thread(
            verify_encrypted_backup, enc_path, enc_key, work_dir=tmp_path
        )
        assert verify_res["ok"] is True
    finally:
        await store.close()

    # 4. Restore encrypted backup into a brand-new data_dir & verify history + rollback survive
    restored_dir = tmp_path / "restored_data"
    await asyncio.to_thread(restored_dir.mkdir, parents=True, exist_ok=True)
    enc_bytes = await asyncio.to_thread(enc_path.read_bytes)
    raw_sqlite = gzip.decompress(decrypt_backup_bytes(enc_bytes, enc_key))
    await asyncio.to_thread((restored_dir / "hakimi.sqlite3").write_bytes, raw_sqlite)

    s_restored = settings.model_copy(
        update={"data_dir": restored_dir, "admin_token": SecretStr(TOKEN)}
    )
    restored_store = Store(s_restored)
    await restored_store.open()
    try:
        assert restored_store.runtime.filters.config.reply_threshold == 0.61
        restored_hist = await restored_store.runtime.list_config_history("filters")
        assert len(restored_hist) == 1
        rb = await restored_store.runtime.rollback_config_history("filters", restored_hist[0]["id"])
        assert rb["status"] == "rolled_back"
        assert restored_store.runtime.filters.config.reply_threshold == 0.49
    finally:
        await restored_store.close()
