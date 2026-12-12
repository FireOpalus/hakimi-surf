"""End-to-end tests for >15 min no-subtitle Bilibili video Colab Whisper pipeline."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from hakimi.event_ledger import EventLedger
from hakimi.media import ModelImage
from hakimi.models import Message
from hakimi.modules import ModuleRegistry
from hakimi.modules.bili_watcher import BiliWatcher
from hakimi.outbound_actions import BiliLookup
from hakimi.security import Rejected
from hakimi.service_turn_bili import _ServiceTurnBiliMixin
from hakimi.song_drive import DRIVE_FILE_SCOPE, FOLDER_MIME, TOKEN_URI, SongDriveStore
from hakimi.system_modules import SystemResources, install_system_modules
from hakimi.system_modules.video_watch import Module as VideoWatchModule
from hakimi.video_policy import VideoWatchConfig
from hakimi.video_watch import VideoAnalysis, VideoWatch
from hakimi.video_whisper import (
    WHISPER_JOB_TYPE,
    WhisperJobPayload,
    format_whisper_transcript,
    on_whisper_job_completed,
    prepare_whisper_dispatch,
    validate_whisper_transcribe_payload,
)
from plugins.bilibili.patrol import learning_source_label
from tests.fakes import FakeGateway

REPO_ROOT = Path(__file__).resolve().parents[1]
BV = "BV1xx411c7mD"


def _load_script(name: str, rel_path: str):
    if name in sys.modules:
        return sys.modules[name]
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


colab_rvc = _load_script("colab_rvc", "scripts/colab_rvc.py")
colab_worker = _load_script("colab_worker", "scripts/colab_worker.py")
colab_remote_whisper = _load_script("colab_remote_whisper", "scripts/colab_remote_whisper.py")
colab_jobs = colab_worker.colab_jobs_mod
colab_jobs_whisper = colab_jobs.whisper


def _write_oauth_file(tmp_path: Path, name: str = "roaming-oauth.json") -> Path:
    path = tmp_path / name
    path.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "1234567890-whispertest.apps.googleusercontent.com",
                "client_secret": "GOCSPX-whisper-secret-1234567890",
                "refresh_token": "1//0gwhisper-refresh-token-1234567890",
                "token_uri": TOKEN_URI,
                "scopes": [DRIVE_FILE_SCOPE],
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


class _FakeSongDriveAPI:
    """In-memory Drive v3 mock supporting folder tree, cache upload, verify, download & DELETE."""

    def __init__(self) -> None:
        self.seq = 0
        self.folders: dict[str, dict[str, Any]] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, dict[str, Any]] = {}
        self.deleted_ids: list[str] = []
        self.access_token = "ya29.whisper_test_ephemeral_token_001"

    def _new_id(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}_{self.seq:010d}"

    def seed_tree(self) -> dict[str, str]:
        root_id = self._new_id("drv_root")
        self.folders[root_id] = {
            "id": root_id,
            "name": "Hakimi_Songs",
            "parents": ["root"],
            "mimeType": FOLDER_MIME,
            "trashed": False,
            "appProperties": {"hakimi_songs_role": "root"},
            "capabilities": {"canAddChildren": True},
        }
        ids = {"root": root_id}
        for sub in ("models", "songs", "inbox", "cache"):
            sid = self._new_id(f"drv_{sub}")
            self.folders[sid] = {
                "id": sid,
                "name": sub,
                "parents": [root_id],
                "mimeType": FOLDER_MIME,
                "trashed": False,
                "appProperties": {"hakimi_songs_role": sub},
                "capabilities": {"canAddChildren": True},
            }
            ids[sub] = sid
        return ids

    def put_file(self, parent_id: str, name: str, data: bytes, mime: str = "audio/mpeg") -> str:
        fid = self._new_id("drv_file")
        self.files[fid] = {
            "id": fid,
            "name": name,
            "parents": [parent_id],
            "mimeType": mime,
            "size": str(len(data)),
            "modifiedTime": "2026-12-12T00:00:00Z",
            "trashed": False,
            "data": bytes(data),
        }
        return fid

    def handle_httpx(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)

        if url == TOKEN_URI:
            return httpx.Response(
                200,
                json={
                    "access_token": self.access_token,
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": DRIVE_FILE_SCOPE,
                },
            )

        # Resumable upload chunk PUT
        if request.method == "PUT" and parsed.path.startswith("/upload/resumable/"):
            sess_id = parsed.path.rsplit("/", 1)[-1]
            sess = self.uploads[sess_id]
            sess["buf"].extend(request.content)
            cr = request.headers.get("Content-Range", "")
            if cr.endswith("/*"):
                end = len(sess["buf"]) - 1
                return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
            fid = sess["existing_id"] or self._new_id("drv_file")
            data = bytes(sess["buf"])
            self.files[fid] = {
                "id": fid,
                "name": sess["name"],
                "parents": [sess["parent_id"]],
                "mimeType": sess["mime"],
                "size": str(len(data)),
                "modifiedTime": "2026-12-12T00:00:00Z",
                "trashed": False,
                "data": data,
            }
            return httpx.Response(
                200,
                json={
                    "id": fid,
                    "name": sess["name"],
                    "mimeType": sess["mime"],
                    "size": str(len(data)),
                },
            )

        # Resumable upload init
        if parsed.path.startswith("/upload/drive/v3/files") and qs.get("uploadType") == [
            "resumable"
        ]:
            meta = json.loads(request.content.decode("utf-8"))
            existing_id = (
                parsed.path.rsplit("/", 1)[-1] if parsed.path != "/upload/drive/v3/files" else None
            )
            parent_id = (
                (meta.get("parents") or [self.files[existing_id]["parents"][0]])[0]
                if existing_id and existing_id in self.files
                else (meta.get("parents") or [""])[0]
            )
            sess_id = self._new_id("up")
            self.uploads[sess_id] = {
                "existing_id": existing_id,
                "parent_id": parent_id,
                "name": meta["name"],
                "mime": request.headers.get("X-Upload-Content-Type", "application/octet-stream"),
                "buf": bytearray(),
            }
            return httpx.Response(
                200,
                headers={"Location": f"https://www.googleapis.com/upload/resumable/{sess_id}"},
            )

        # Drive v3 files endpoints
        if parsed.path == "/drive/v3/files" and request.method == "GET":
            q = (qs.get("q") or [""])[0]
            items = list(self.folders.values()) + list(self.files.values())
            matched = []
            for item in items:
                if item.get("trashed"):
                    continue
                if f"mimeType = '{FOLDER_MIME}'" in q and item["mimeType"] != FOLDER_MIME:
                    continue
                if f"mimeType != '{FOLDER_MIME}'" in q and item["mimeType"] == FOLDER_MIME:
                    continue
                m_parent = re.search(r"'([^']+)' in parents", q)
                if m_parent and m_parent.group(1) not in (item.get("parents") or []):
                    continue
                m_name = re.search(r"name = '([^']+)'", q)
                if m_name and item.get("name") != m_name.group(1):
                    continue
                matched.append({k: v for k, v in item.items() if k != "data"})
            return httpx.Response(200, json={"files": matched})

        if parsed.path == "/drive/v3/files" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            fid = self._new_id("drv_dir")
            entry = {
                "id": fid,
                "name": body["name"],
                "parents": body.get("parents", ["root"]),
                "mimeType": body.get("mimeType", FOLDER_MIME),
                "trashed": False,
                "appProperties": body.get("appProperties", {}),
                "capabilities": {"canAddChildren": True},
            }
            self.folders[fid] = entry
            return httpx.Response(200, json=entry)

        if parsed.path.startswith("/drive/v3/files/"):
            fid = parsed.path.rsplit("/", 1)[-1]
            if request.method == "DELETE":
                if fid not in self.files:
                    return httpx.Response(404, json={"error": {"message": "not found"}})
                self.files.pop(fid, None)
                self.deleted_ids.append(fid)
                return httpx.Response(204)
            obj = self.files.get(fid) or self.folders.get(fid)
            if obj is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            if qs.get("alt") == ["media"]:
                return httpx.Response(200, content=obj.get("data", b""))
            return httpx.Response(200, json={k: v for k, v in obj.items() if k != "data"})

        return httpx.Response(404, json={"error": {"message": f"unhandled {url}"}})

    def worker_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        _ = timeout
        req = httpx.Request(method, url, headers=headers, content=body or b"")
        resp = self.handle_httpx(req)
        return resp.status_code, dict(resp.headers), resp.content


class _FakeNasTransport:
    def __init__(self, handler, capabilities=("bili.video_fetch", "bili.video_storyboard")) -> None:
        self._handler = handler
        self.capabilities = tuple(capabilities)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def connected(self) -> bool:
        return True

    async def call(self, action: str, params: dict[str, Any], **_kw: Any):
        self.calls.append((action, dict(params)))
        res = self._handler(action, params)
        if asyncio.iscoroutine(res):
            return await res
        return res


# ---------------------------------------------------------------------------
# 1. Payload validation & static redlines
# ---------------------------------------------------------------------------


def test_whisper_payload_validation_and_static_isolation_redlines():
    valid_sha = "A" * 64
    raw = {
        "bvid": BV,
        "page": 2,
        "audio_file_id": "drv_file_0000000001",
        "audio_filename": "whisper_abc123.mp3",
        "audio_sha256": valid_sha,
        "duration_sec": 1850.5,
        "language": "zh",
        "model_size": "large-v3-turbo",
    }
    parsed = validate_whisper_transcribe_payload(raw)
    assert parsed["audio_sha256"] == "a" * 64
    assert parsed["bvid"] == BV
    assert parsed["page"] == 2
    assert WhisperJobPayload.model_validate(raw).model_size == "large-v3-turbo"
    assert colab_jobs_whisper.WhisperTranscribePayload.model_validate(raw).audio_sha256 == "a" * 64

    bad_cases: list[dict[str, Any]] = [
        {**raw, "extra_field": 1},
        {**raw, "bvid": "av12345"},
        {**raw, "page": True},
        {**raw, "page": 0},
        {**raw, "audio_file_id": "root"},
        {**raw, "audio_filename": "../evil.mp3"},
        {**raw, "audio_sha256": "zz" * 32},
        {**raw, "duration_sec": 0},
        {**raw, "duration_sec": 7201},
        {**raw, "duration_sec": True},
        {**raw, "language": "fr"},
        {**raw, "model_size": "giant"},
    ]
    for bad in bad_cases:
        with pytest.raises(Rejected, match="colab_invalid_job"):
            validate_whisper_transcribe_payload(bad)
        with pytest.raises(ValidationError):
            colab_jobs_whisper.WhisperTranscribePayload.model_validate(bad)

    # Mandatory Redline #2: ZERO bilibili_surf cookies / Bilibili API calls in Colab worker scripts
    for rel in ("scripts/colab_jobs/whisper.py", "scripts/colab_remote_whisper.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for forbidden in (
            "api.bilibili.com",
            "SESSDATA",
            "bili_jct",
            "bilibili_surf",
            "colab-adc.json",
        ):
            assert forbidden not in src, f"Forbidden token {forbidden!r} found in {rel}"


# ---------------------------------------------------------------------------
# 2. Remote Whisper script + colab_rvc probe_warm_session & exec_remote_worker
# ---------------------------------------------------------------------------


def test_remote_whisper_bounding_sha_verification_cleanup_and_rvc_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1) Bounded transcript output caps segments & total chars
    many = [{"start": float(i), "end": float(i + 1), "text": "段" * 80} for i in range(1500)]
    bounded = colab_remote_whisper.build_bounded_transcript_payload(
        many,
        language="zh",
        language_probability=0.95,
        duration_sec=2400.0,
        model_size="large-v3-turbo",
        device="cuda",
        compute_type="float16",
    )
    assert bounded["truncated"] is True
    assert bounded["segment_count"] <= colab_remote_whisper.MAX_TRANSCRIPT_SEGMENTS
    total_chars = sum(len(s["text"]) for s in bounded["segments"])
    assert total_chars <= colab_remote_whisper.MAX_TRANSCRIPT_CHARS

    # 2) Inner ffmpeg command enforces `-protocol_whitelist file`
    assert '"-protocol_whitelist"' in colab_remote_whisper._TRANSCRIBE_INNER_SCRIPT
    assert '"file"' in colab_remote_whisper._TRANSCRIBE_INNER_SCRIPT

    # 3) action_transcribe enforces SHA-256 and deletes staged audio in finally
    audio = tmp_path / "staged.mp3"
    audio_bytes = b"ID3-whisper-remote-audio-sample"
    audio.write_bytes(audio_bytes)
    good_sha = hashlib.sha256(audio_bytes).hexdigest()
    out_json = tmp_path / "out" / "transcript.json"

    with pytest.raises(ValueError, match="whisper_audio_sha256_mismatch"):
        colab_remote_whisper.action_transcribe(
            audio_path=audio,
            output_json=out_json,
            expected_sha256="0" * 64,
            cleanup_audio=True,
        )
    assert not audio.exists()  # Cleaned up even on SHA mismatch!

    audio.write_bytes(audio_bytes)
    venv_dir = tmp_path / "whisper-venv"
    (venv_dir / "bin").mkdir(parents=True)
    (venv_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    marker = tmp_path / ".hakimi_whisper_setup_done"
    marker.write_text("ok\n", encoding="utf-8")

    monkeypatch.setattr(
        colab_remote_whisper,
        "_run_whisper_subprocess",
        lambda *_a, **_kw: {
            "language": "zh",
            "language_probability": 0.99,
            "duration_sec": 1200.0,
            "device": "cuda",
            "compute_type": "float16",
            "segments": [
                {"start": 0.0, "end": 5.5, "text": "大家好今天来深度解析长视频"},
                {"start": 65.0, "end": 72.3, "text": "第二部分我们看看关键原理"},
            ],
        },
    )
    res = colab_remote_whisper.action_transcribe(
        audio_path=audio,
        output_json=out_json,
        expected_sha256=good_sha,
        venv_dir=venv_dir,
        marker_path=marker,
        cleanup_audio=True,
    )
    assert res["segment_count"] == 2
    assert out_json.is_file()
    assert not audio.exists()
    assert json.loads(out_json.read_text(encoding="utf-8"))["language"] == "zh"

    # 4) probe_warm_session emits whisper_ready when present in remote output
    monkeypatch.setattr(
        colab_rvc,
        "_run_colab",
        lambda args, **kw: (
            0,
            '__HAKIMI_WARM_PROBE__={"ok": true, "setup_ready": true, '
            '"sep_ready": false, "svc_ready": false, "rvc_ready": false, "whisper_ready": true}\n',
        ),
    )
    probe = colab_rvc.probe_warm_session("warm-whisper")
    assert probe["healthy"] is True
    assert probe["whisper_ready"] is True

    # 5) exec_remote_worker forwards custom remote_script_path
    captured_args: list[list[str]] = []
    monkeypatch.setattr(
        colab_rvc,
        "_run_colab",
        lambda args, **kw: (captured_args.append(list(args)), (0, "__HAKIMI_COLAB_STATUS__=OK\n"))[
            1
        ],
    )
    colab_rvc.exec_remote_worker(
        "sess-1",
        "setup",
        {},
        remote_script_path=colab_rvc.REMOTE_WHISPER_WORKER_PATH,
    )
    assert str(colab_rvc.REMOTE_WHISPER_WORKER_PATH) in captured_args[0]


# ---------------------------------------------------------------------------
# 3. Host Worker WhisperTranscribeHandler + cache scope & warm pool
# ---------------------------------------------------------------------------


async def test_colab_worker_whisper_handler_scope_warm_pool_and_fallback(tmp_path: Path):
    drive_api = _FakeSongDriveAPI()
    tree = drive_api.seed_tree()
    audio_bytes = b"ID3-staged-whisper-mp3-content" * 32
    audio_sha = hashlib.sha256(audio_bytes).hexdigest()
    cache_fid = drive_api.put_file(tree["cache"], "whisper_task1.mp3", audio_bytes)
    inbox_fid = drive_api.put_file(tree["inbox"], "outside.mp3", audio_bytes)

    seen_calls: list[dict[str, Any]] = []

    def fake_whisper_runner(**kwargs):
        seen_calls.append(dict(kwargs))
        return {
            "assigned_gpu": "L4",
            "session_kept": bool(kwargs.get("keep_session_on_success")),
            "transcript": {
                "language": "zh",
                "language_probability": 0.97,
                "duration_sec": 1800.0,
                "model_size": kwargs.get("model_size", "large-v3-turbo"),
                "device": "cuda",
                "segment_count": 1,
                "truncated": False,
                "segments": [{"start": 10.0, "end": 18.5, "text": "这是 Whisper 转写正文"}],
            },
            "acceleration": {"drive_direct": bool(kwargs.get("drive_access_token"))},
        }

    cfg = colab_worker.WorkerConfig(
        token="worker-whisper-secret-token-1234",
        work_root=tmp_path / "work",
        drive_direct_enabled=True,
        warm_pool_enabled=True,
        warm_idle_ttl_seconds=180,
        warm_allowed_gpus=("L4", "T4"),
    )
    stopped: list[str] = []
    app = colab_worker.create_worker_app(
        cfg,
        drive_transport=drive_api.worker_transport,
        usage_fn=lambda: {"reachable": True, "compute_units": 50.0, "active_sessions": 0},
        stop_session_fn=lambda s: stopped.append(s),
        probe_session_fn=lambda s: {"healthy": True, "setup_ready": True, "whisper_ready": True},
        job_overrides={"whisper_runner": fake_whisper_runner},
    )
    state = app.state.worker_state
    headers = {"Authorization": f"Bearer {cfg.token}"}
    ephem_tok = "ya29.ephemeral_whisper_tok_secret_999"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:12146",
    ) as client:
        # 1) Reject file outside `cache/` folder (e.g., residing in `inbox/`)
        bad_jid = "a" * 32
        r_bad = await client.post(
            "/v1/jobs",
            headers=headers,
            json={
                "job_id": bad_jid,
                "job_type": WHISPER_JOB_TYPE,
                "gpu_candidates": ["L4", "T4"],
                "payload": {
                    "bvid": BV,
                    "page": 1,
                    "audio_file_id": inbox_fid,
                    "audio_filename": "outside.mp3",
                    "audio_sha256": audio_sha,
                    "duration_sec": 1800.0,
                },
                "dispatch_context": {
                    "drive": {
                        "access_token": ephem_tok,
                        "folders": {"cache": tree["cache"]},
                        "files": {
                            "whisper_audio_file_id": inbox_fid,
                            "whisper_audio_name": "outside.mp3",
                            "whisper_audio_sha256": audio_sha,
                        },
                    }
                },
            },
        )
        assert r_bad.status_code == 202
        await state.tasks[bad_jid]
        st_bad = (await client.get(f"/v1/jobs/{bad_jid}", headers=headers)).json()
        assert st_bad["status"] == "failed"
        assert st_bad["error_code"] == "drive_file_outside_scope"
        assert ephem_tok not in json.dumps(st_bad)
        assert not seen_calls

        # 2) Valid cache file succeeds, parks L4 warm session, never leaks token
        ok_jid = "b" * 32
        r_ok = await client.post(
            "/v1/jobs",
            headers=headers,
            json={
                "job_id": ok_jid,
                "job_type": WHISPER_JOB_TYPE,
                "gpu_candidates": ["L4", "T4"],
                "payload": {
                    "bvid": BV,
                    "page": 1,
                    "audio_file_id": cache_fid,
                    "audio_filename": "whisper_task1.mp3",
                    "audio_sha256": audio_sha,
                    "duration_sec": 1800.0,
                },
                "dispatch_context": {
                    "drive": {
                        "access_token": ephem_tok,
                        "folders": {"cache": tree["cache"]},
                        "files": {
                            "whisper_audio_file_id": cache_fid,
                            "whisper_audio_name": "whisper_task1.mp3",
                            "whisper_audio_sha256": audio_sha,
                        },
                    }
                },
            },
        )
        assert r_ok.status_code == 202
        await state.tasks[ok_jid]
        st_ok = (await client.get(f"/v1/jobs/{ok_jid}", headers=headers)).json()
        assert st_ok["status"] == "succeeded"
        assert st_ok["assigned_gpu"] == "L4"
        assert st_ok["result"]["bvid"] == BV
        assert st_ok["result"]["segment_count"] == 1
        assert ephem_tok not in json.dumps(st_ok)
        assert len(state.warm_pool.snapshot()) == 1
        assert state.warm_pool.snapshot()[0]["gpu"] == "L4"

        # 3) Second job reuses warm L4 session
        ok_jid2 = "c" * 32
        r_ok2 = await client.post(
            "/v1/jobs",
            headers=headers,
            json={
                "job_id": ok_jid2,
                "job_type": WHISPER_JOB_TYPE,
                "gpu_candidates": ["L4", "T4"],
                "payload": {
                    "bvid": BV,
                    "page": 2,
                    "audio_file_id": cache_fid,
                    "audio_filename": "whisper_task1.mp3",
                    "audio_sha256": audio_sha,
                    "duration_sec": 1800.0,
                },
                "dispatch_context": {
                    "drive": {
                        "access_token": ephem_tok,
                        "folders": {"cache": tree["cache"]},
                        "files": {
                            "whisper_audio_file_id": cache_fid,
                            "whisper_audio_name": "whisper_task1.mp3",
                            "whisper_audio_sha256": audio_sha,
                        },
                    }
                },
            },
        )
        assert r_ok2.status_code == 202
        await state.tasks[ok_jid2]
        assert seen_calls[-1]["reuse_session"] is True
        assert seen_calls[-1]["reused_gpu"] == "L4"


# ---------------------------------------------------------------------------
# 4. SongDriveStore upload_cache_bytes & delete_cache_file parent guard
# ---------------------------------------------------------------------------


async def test_song_drive_cache_upload_and_strict_delete_scope(settings, store, tmp_path: Path):
    oauth = _write_oauth_file(tmp_path)
    s = settings.model_copy(update={"song_drive_oauth_file": str(oauth)})
    api = _FakeSongDriveAPI()
    tree = api.seed_tree()
    inbox_fid = api.put_file(tree["inbox"], "keep_me.mp3", b"INBOX-SONG")

    async with httpx.AsyncClient(transport=httpx.MockTransport(api.handle_httpx)) as client:
        drive = SongDriveStore(s, store, http=client)
        await drive.initialize()

        up = await drive.upload_cache_bytes("whisper_demo.mp3", b"ID3-cached-audio")
        cache_fid = up["file_id"]
        assert api.files[cache_fid]["parents"] == [tree["cache"]]

        # Deleting a file outside `cache/` MUST fail and NEVER issue DELETE
        with pytest.raises(Rejected, match="song_drive_file_outside_scope"):
            await drive.delete_cache_file(inbox_fid)
        assert inbox_fid in api.files
        assert inbox_fid not in api.deleted_ids

        # Deleting the file inside `cache/` succeeds and returns True; repeat returns False (404)
        assert await drive.delete_cache_file(cache_fid) is True
        assert cache_fid not in api.files
        assert await drive.delete_cache_file(cache_fid) is False


# ---------------------------------------------------------------------------
# 5. End-to-end VideoWatch + SystemModule + Cache + Chat/Patrol Backflow
# ---------------------------------------------------------------------------


async def test_video_watch_whisper_queue_completion_backflow_and_7day_cache(
    settings, store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    oauth = _write_oauth_file(tmp_path)
    s = settings.model_copy(
        update={
            "song_drive_oauth_file": str(oauth),
            "colab_worker_url": "http://127.0.0.1:12146",
            "colab_worker_token": SecretStr("colab-secret-token-123456"),
        }
    )
    drive_api = _FakeSongDriveAPI()
    tree = drive_api.seed_tree()

    now_box = [1_700_000_000.0]
    raw_mp3 = b"ID3-long-video-audio" * 50
    mp3_sha = hashlib.sha256(raw_mp3).hexdigest()
    sb_bytes = b"\xff\xd8\xff\xe0videoshot-3x3" + b"0" * 64
    sb_b64 = base64.b64encode(sb_bytes).decode("ascii")
    mid = "d" * 32
    nas_released: list[str] = []

    def nas_handler(action: str, params: dict[str, Any]):
        if action == "bili.video_fetch":
            assert params["mode"] == "audio_keyframes"
            assert params["max_audio_seconds"] == 3600
            return {
                "media_id": mid,
                "mode": "audio_keyframes",
                "duration": 2400.0,
                "byte_size": len(raw_mp3),
                "sha256": mp3_sha,
                "mime_type": "audio/mp3",
                "total_chunks": 1,
                "chunk_size": 524_288,
                "storyboard_b64": sb_b64,
            }
        if action == "bili.media_chunk":
            return {
                "media_id": mid,
                "seq": 0,
                "data_b64": base64.b64encode(raw_mp3).decode("ascii"),
                "bytes": len(raw_mp3),
                "eof": True,
            }
        if action == "bili.media_release":
            nas_released.append(params["media_id"])
            return {"ok": True}
        if action == "bili.video_storyboard":
            return {"mime_type": "image/jpeg", "source": "videoshot", "data_b64": sb_b64}
        raise AssertionError(f"unexpected NAS action: {action}")

    gateway = FakeGateway()
    ledger = EventLedger(s, store, clock=lambda: now_box[0])
    await ledger.initialize()

    submitted_jobs: list[dict[str, Any]] = []
    registered_specs: dict[str, dict[str, Any]] = {}

    class _FakeCompute:
        def __init__(self) -> None:
            self.config = SimpleNamespace(enabled=True)

        def configured(self) -> bool:
            return True

        def register_job_type(self, job_type: str, **kw: Any) -> None:
            registered_specs[job_type] = kw

        async def submit_job(
            self, job_type: str, payload: dict[str, Any], *, requester: str = "owner"
        ) -> dict[str, Any]:
            clean = validate_whisper_transcribe_payload(payload)
            jid = f"{len(submitted_jobs) + 1:032x}"
            job = {
                "id": jid,
                "job_type": job_type,
                "requester": requester,
                "payload": clean,
                "status": "queued",
            }
            submitted_jobs.append(job)
            return job

    fake_compute = _FakeCompute()
    alerts: list[tuple[str, str]] = []

    class _FakeProactive:
        async def alert(self, code: str, text: str) -> None:
            alerts.append((code, text))

    watcher_stub = SimpleNamespace(
        credentials_epoch=0,
        creds={"sessdata": "s"},
        _ensure_current=lambda: None,
        _risk=lambda r: None,
    )
    registry = ModuleRegistry()
    async with httpx.AsyncClient(transport=httpx.MockTransport(drive_api.handle_httpx)) as client:
        drive = SongDriveStore(s, store, http=client)
        await drive.initialize()
        svc = SimpleNamespace(
            s=s,
            store=store,
            ai=gateway,
            bili_watcher=watcher_stub,
            node_transport=_FakeNasTransport(nas_handler),
            colab_compute=fake_compute,
            song_drive=drive,
            event_ledger=ledger,
            proactive=_FakeProactive(),
            modules=registry,
            secrets=[],
            world_state=SimpleNamespace(
                events=[],
                publish_event=None,
            ),
        )
        world_events: list[tuple[Any, ...]] = []

        async def _pub_event(*args: Any, **kwargs: Any) -> None:
            world_events.append((args, kwargs))

        svc.world_state.publish_event = _pub_event
        watch = VideoWatch(svc, clock=lambda: now_box[0])
        svc.video_watch = watch
        vw_mod = VideoWatchModule(SystemResources(s, store, gateway, None, svc), registry)
        await vw_mod.initialize()
        await watch.set_config(VideoWatchConfig(enabled=True, max_seconds=900, daily_limit=5))

        # SystemModule registered `whisper_transcribe` with L4 -> T4, timeout=1200
        assert WHISPER_JOB_TYPE in registered_specs
        spec = registered_specs[WHISPER_JOB_TYPE]
        assert spec["default_gpu"] == "L4"
        assert spec["fallback_gpus"] == ("T4",)
        assert spec["allowed_gpus"] == ("L4", "T4", "A100")
        assert spec["timeout_seconds"] == 1200
        assert spec["owner_module"] == "video_watch"

        # 1) Chat origin >15min no-subtitle video -> queues non-blocking Whisper job
        owner_msg = Message(
            platform="onebot",
            bot_id="10000",
            event_id="ev-whisper-1",
            kind="private",
            conversation_id=s.owner_qq_id,
            user_id=s.owner_qq_id,
            text=f"帮我看下这个长视频 {BV}",
            addressed=True,
            created_at=now_box[0],
        )
        mat = {
            "bvid": BV,
            "title": "四十分钟无字幕深度纪录片",
            "description": "硬核科普",
            "duration": 2400,
            "subtitle_excerpt": "",
            "material_scope": "metadata_only",
        }
        queued_res = await watch.analyze(BV, mat, "subj-owner", "chat", message=owner_msg)
        assert queued_res.mode == "whisper_queued"
        assert queued_res.material_scope == "whisper_pending"
        assert queued_res.reason == "whisper_queued"
        assert len(submitted_jobs) == 1
        assert submitted_jobs[0]["requester"] == "video_watch"
        assert nas_released == [mid]
        staged_fid = submitted_jobs[0]["payload"]["audio_file_id"]
        assert staged_fid in drive_api.files
        assert drive_api.files[staged_fid]["parents"] == [tree["cache"]]

        # Duplicate request while queued does not submit a second GPU job
        dup_res = await watch.analyze(BV, mat, "subj-owner", "chat", message=owner_msg)
        assert dup_res.mode == "whisper_queued"
        assert len(submitted_jobs) == 1

        # Status surfaces pending Whisper task count
        st = await watch.status()
        assert st["whisper_pending_count"] == 1
        assert st["whisper_ready"] is True
        assert len(st["recent_whisper_tasks"]) == 1

        # 2) pre_dispatch builds least-privilege cache-only Drive dispatch_context
        dispatch_ctx = await prepare_whisper_dispatch(drive, submitted_jobs[0])
        assert set(dispatch_ctx["drive"]["folders"].keys()) == {"cache"}
        assert dispatch_ctx["drive"]["folders"]["cache"] == tree["cache"]
        assert dispatch_ctx["drive"]["files"]["whisper_audio_file_id"] == staged_fid
        assert dispatch_ctx["drive"]["files"]["whisper_audio_sha256"] == mp3_sha

        # 3) Async completion synthesizes summary, deletes cache file, posts ledger & backflows
        spoken_calls: list[tuple[Any, Any]] = []

        async def _fake_speak_proactive(service_arg, target_msg_arg, call_arg):
            spoken_calls.append((target_msg_arg, call_arg))
            return SimpleNamespace(status="done", reason="sent")

        monkeypatch.setattr("hakimi.video_whisper.speak_proactive", _fake_speak_proactive)
        monkeypatch.setattr(
            "hakimi.video_whisper.resolve_social_message",
            lambda _svc, _scope, **_kw: owner_msg,
        )

        completed_job = {
            **submitted_jobs[0],
            "status": "succeeded",
            "result": {
                "bvid": BV,
                "page": 1,
                "language": "zh",
                "language_probability": 0.98,
                "duration_sec": 2400.0,
                "model_size": "large-v3-turbo",
                "device": "cuda",
                "segment_count": 2,
                "truncated": False,
                "segments": [
                    {"start": 12.0, "end": 25.0, "text": "开篇介绍了整套架构的核心原理"},
                    {"start": 1205.0, "end": 1230.0, "text": "中段演示了实测性能对比数据"},
                ],
            },
        }
        await on_whisper_job_completed(watch, drive, completed_job)

        # Transient cache audio MUST be deleted in finally!
        assert staged_fid not in drive_api.files
        assert staged_fid in drive_api.deleted_ids
        assert (await watch.status())["whisper_pending_count"] == 0

        # Gemini screen + generate received formatted transcript + videoshot ModelImage
        gen_calls = [c for c in gateway.calls if c[0] == "generate"]
        assert gen_calls
        last_gen = gen_calls[-1]
        assert last_gen[1]["analysis_mode"] == "whisper_keyframes"
        assert last_gen[1]["material_scope"] == "whisper_transcript"
        assert "[00:12-00:25]" in last_gen[1]["subtitle_excerpt"]
        assert "[20:05-20:30]" in last_gen[1]["subtitle_excerpt"]
        assert len(last_gen[3]["images"]) == 1
        assert isinstance(last_gen[3]["images"][0], ModelImage)

        # Backflow delivered via speak_proactive & consumed owner_private ledger entry
        assert len(spoken_calls) == 1
        assert spoken_calls[0][1].ticket["direct_reply"] is True
        pending_ledger = await ledger.read(
            source_module="video_watch",
            include_owner_private=True,
            include_settled=False,
            now=now_box[0],
        )
        assert pending_ledger == []
        all_ledger = await ledger.read(
            source_module="video_watch",
            include_owner_private=True,
            include_settled=True,
            now=now_box[0],
        )
        consumed_ledger = [ev for ev in all_ledger if ev.status == "consumed"]
        assert len(consumed_ledger) == 1
        assert consumed_ledger[0].visibility == "owner_private"

        # 4) 7-day transcript cache hit: re-analyzing within 7 days skips Colab queue completely!
        now_box[0] += 3 * 86400.0
        cached_res = await watch.analyze(BV, mat, "subj-owner", "chat", message=owner_msg)
        assert cached_res.mode == "whisper_keyframes"
        assert cached_res.material_scope == "whisper_transcript"
        assert cached_res.reason is None
        assert len(submitted_jobs) == 1  # Still only 1 Colab job ever submitted!

        # 5) Patrol origin completion updates bili_watched_history + publishes bili_video_watched
        now_box[0] += 10 * 86400.0  # Expire 7-day cache
        async with store.transaction():
            await store.db.execute(
                "CREATE TABLE IF NOT EXISTS bili_watched_history ("
                "bvid TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL, "
                "created REAL NOT NULL, summary BLOB)"
            )
            await store.db.execute(
                "INSERT INTO bili_watched_history VALUES (?,?,?,?,NULL)",
                (BV, "patrol-run-1", "whisper_queued", now_box[0]),
            )
        patrol_res = await watch.analyze(BV, mat, "subj-patrol", "patrol")
        assert patrol_res.mode == "whisper_queued"
        assert len(submitted_jobs) == 2
        patrol_job = {
            **submitted_jobs[1],
            "status": "succeeded",
            "result": completed_job["result"],
        }
        await on_whisper_job_completed(watch, drive, patrol_job)
        async with store.lock:
            hrow = await store.one(
                "SELECT status, summary FROM bili_watched_history WHERE bvid=?", (BV,)
            )
        assert hrow["status"] == "done"
        opened_hist = store.vault.open("bili-learn:" + BV, hrow["summary"])
        assert opened_hist.startswith(f"公开长片转写学习 · {BV}\n")
        assert len(world_events) == 1
        assert world_events[0][0][:2] == ("bilibili_surf", "bili_video_watched")

        # 6) Failure path cleans up Drive cache file and alerts Owner
        now_box[0] += 10 * 86400.0
        fail_res = await watch.analyze(BV, mat, "subj-owner", "chat", message=owner_msg)
        assert fail_res.mode == "whisper_queued"
        assert len(submitted_jobs) == 3
        fail_fid = submitted_jobs[2]["payload"]["audio_file_id"]
        assert fail_fid in drive_api.files
        await on_whisper_job_completed(
            watch,
            drive,
            {**submitted_jobs[2], "status": "failed", "error_code": "job_timeout"},
        )
        assert fail_fid not in drive_api.files
        assert len(alerts) == 1
        assert alerts[0][0] == f"video_whisper_failed_{BV}"


async def test_video_watch_whisper_song_finder_fallback_and_disabled_fallback(
    settings, store, tmp_path: Path
):
    oauth = _write_oauth_file(tmp_path)
    s = settings.model_copy(update={"song_drive_oauth_file": str(oauth)})
    drive_api = _FakeSongDriveAPI()
    drive_api.seed_tree()
    sb_bytes = b"\xff\xd8\xff\xe0videoshot-fallback" + b"0" * 64
    sb_b64 = base64.b64encode(sb_bytes).decode("ascii")

    # NAS has storyboard only (video_fetch unavailable), song_finder is online
    def sb_only_nas(action: str, params: dict[str, Any]):
        if action == "bili.video_storyboard":
            return {"mime_type": "image/jpeg", "source": "videoshot", "data_b64": sb_b64}
        raise Rejected("video_download_unavailable")

    bus_calls: list[tuple[str, str, dict[str, Any]]] = []

    class _FakeBus:
        def has_tool(self, plugin_id: str, action: str, *, require_enabled: bool = True) -> bool:
            return plugin_id == "song_finder" and action == "song_finder.fetch_source"

        async def invoke_tool(self, plugin_id: str, action: str, args: dict[str, Any], **_kw):
            bus_calls.append((plugin_id, action, dict(args)))
            return SimpleNamespace(
                data={"duration_sec": 1800.0, "mime_type": "audio/mpeg"},
                blob=b"ID3-song-finder-fallback-mp3" * 20,
                blob_mime_type="audio/mpeg",
                blob_filename=f"{BV}.mp3",
            )

    submitted: list[dict[str, Any]] = []

    class _FakeCompute:
        config = SimpleNamespace(enabled=True)

        def configured(self) -> bool:
            return True

        async def submit_job(self, job_type: str, payload: dict[str, Any], *, requester: str = ""):
            job = {"id": "f" * 32, "job_type": job_type, "payload": payload, "requester": requester}
            submitted.append(job)
            return job

    gateway = FakeGateway()
    watcher_stub = SimpleNamespace(
        credentials_epoch=0, creds={"sessdata": "s"}, _ensure_current=lambda: None
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(drive_api.handle_httpx)) as client:
        drive = SongDriveStore(s, store, http=client)
        await drive.initialize()
        svc = SimpleNamespace(
            s=s,
            store=store,
            ai=gateway,
            bili_watcher=watcher_stub,
            node_transport=_FakeNasTransport(sb_only_nas, capabilities=("bili.video_storyboard",)),
            plugin_bus=_FakeBus(),
            colab_compute=_FakeCompute(),
            song_drive=drive,
            secrets=[],
        )
        watch = VideoWatch(svc, clock=lambda: 1_700_000_000.0)
        await watch.initialize()
        await watch.set_config(VideoWatchConfig(enabled=True, max_seconds=900))

        mat = {"bvid": BV, "title": "长视频兜底", "duration": 1800, "subtitle_excerpt": ""}
        res = await watch.analyze(BV, mat, "subj", "patrol")
        assert res.mode == "whisper_queued"
        assert len(bus_calls) == 1
        assert bus_calls[0][2]["candidate_id"] == f"bilibili_public:{BV}"
        assert len(submitted) == 1

        # When colab_whisper_enabled=False, falls back cleanly to CN videoshot storyboard
        await watch.set_config(
            VideoWatchConfig(enabled=True, max_seconds=900, colab_whisper_enabled=False)
        )
        res_off = await watch.analyze(BV, mat, "subj", "patrol")
        assert res_off.mode == "cn_storyboard"
        assert len(submitted) == 1


# ---------------------------------------------------------------------------
# 6. Submodule bili_watcher, plugin patrol labels, service_turn_bili & Admin UI
# ---------------------------------------------------------------------------


async def test_labels_bili_watcher_service_turn_bili_and_admin_csp(settings, store):
    # 1) Remote plugin learning_source_label
    assert learning_source_label("whisper_keyframes", "whisper_transcript") == "公开长片转写学习"
    assert learning_source_label("whisper_queued", "whisper_pending") == "公开长片转写排队"

    # 2) Format timestamped transcript (including >= 1h HH:MM:SS)
    formatted = format_whisper_transcript(
        [
            {"start": 5.0, "end": 12.0, "text": "第一句"},
            {"start": 3661.0, "end": 3665.0, "text": "超过一小时"},
        ]
    )
    assert "[00:05-00:12] 第一句" in formatted
    assert "[01:01:01-01:01:05] 超过一小时" in formatted

    # 3) Submodule BiliWatcher._learn_video labels for whisper_keyframes & whisper_queued
    svc_stub = SimpleNamespace(
        s=settings,
        store=store,
        ai=FakeGateway(),
        secrets=[],
        video_watch=SimpleNamespace(
            analyze=None,
        ),
    )
    bw = BiliWatcher(svc_stub)

    async def _fake_analyze_done(*_a, **_kw):
        return VideoAnalysis("总结正文", "whisper_transcript", "whisper_keyframes", None)

    svc_stub.video_watch.analyze = _fake_analyze_done
    _, lbl_done, _ = await bw._learn_video(BV, {"title": "t"}, "subj")
    assert lbl_done == "公开长片转写学习"

    async def _fake_analyze_queued(*_a, **_kw):
        return VideoAnalysis("正在排队转写", "whisper_pending", "whisper_queued", "whisper_queued")

    svc_stub.video_watch.analyze = _fake_analyze_queued
    _, lbl_q, _ = await bw._learn_video(BV, {"title": "t"}, "subj")
    assert lbl_q == "公开长片转写排队"
    await bw.close()

    # 4) service_turn_bili._execute_bili_watch propagates whisper_queued status cleanly
    class _DummyTurn(_ServiceTurnBiliMixin):
        def __init__(self) -> None:
            self.s = settings
            self.store = SimpleNamespace(
                groups=SimpleNamespace(phase=lambda *a, **kw: None),
                transaction=store.transaction,
                db=store.db,
            )
            self.bili = SimpleNamespace(video=self._video)
            self.bili_watcher = SimpleNamespace(public_material=self._pm)
            self.video_watch = SimpleNamespace(
                config=SimpleNamespace(enabled=False),
                analyze=_fake_analyze_queued,
            )
            self.bot_guard = SimpleNamespace(known_bot=lambda _m: False)
            self.recorded: list[str] = []

        async def _video(self, bvid: str):
            return SimpleNamespace(bvid=bvid, title="长视频测试")

        async def _pm(self, video_meta, **_kw):
            return {"bvid": video_meta.bvid, "title": video_meta.title, "duration": 2400}

        async def _message_guard(self, _ctx) -> None:
            return None

        def record(self, key: str) -> None:
            self.recorded.append(key)

    msg = Message(
        platform="onebot",
        bot_id="10000",
        event_id="ev-turn-1",
        kind="private",
        conversation_id=settings.owner_qq_id,
        user_id=settings.owner_qq_id,
        text=f"看下 {BV}",
        addressed=True,
        created_at=1_700_000_000.0,
    )
    ctx = SimpleNamespace(
        job={"id": "j1", "subject": "subj", "expires": 1_700_000_900.0},
        message=msg,
        members=[],
        direct=msg.text,
        guard=lambda: None,
        payload={},
        deep=False,
        public=False,
        sandbox=False,
        aff_active=False,
        caps=SimpleNamespace(allow_bili_summary=True, allow_video_watch=True),
    )
    turn = _DummyTurn()
    await turn._execute_bili_watch(ctx, BiliLookup(mode="watch_video", query=BV))
    assert ctx.payload["bili_watch_status"] == "whisper_queued"
    assert ctx.payload["bili_watch_findings"]["whisper_queued"] is True
    assert ctx.payload["bili_watch_findings"]["mode"] == "whisper_queued"

    # 5) SystemModule topology & graceful degradation without song_studio / colab_compute
    registry = ModuleRegistry()
    svc_min = SimpleNamespace(
        s=settings,
        store=store,
        ai=FakeGateway(),
        sender=None,
        sessions=None,
        modules=registry,
        owner_dialogue_lock=asyncio.Lock(),
    )
    install_system_modules(registry, SystemResources(settings, store, svc_min.ai, None, svc_min))
    names = list(registry.systems.keys())
    assert names.index("colab_compute") < names.index("video_watch")
    assert names.index("event_ledger") < names.index("video_watch")

    # 6) Admin UI labels, controls, and strict CSP compliance (zero inline handlers/styles)
    colab_js = (REPO_ROOT / "admin" / "src" / "js" / "08b-colab.js").read_text(encoding="utf-8")
    assert "whisper_transcribe:'长视频 Whisper 转写'" in colab_js
    assert "video_watch:'双轨看片引擎'" in colab_js
    assert "p.bvid" in colab_js

    media_html = (REPO_ROOT / "admin" / "src" / "views" / "media.html").read_text(encoding="utf-8")
    bili_js = (REPO_ROOT / "admin" / "src" / "js" / "07a-bili-memes.js").read_text(encoding="utf-8")
    for elem_id in (
        "video-watch-whisper-enabled",
        "video-watch-whisper-max-seconds",
        "video-watch-whisper-model",
    ):
        assert elem_id in media_html
        assert elem_id in bili_js
    assert not re.search(r"\son[a-z]+\s*=", media_html, re.I)
    assert not re.search(r"\sstyle\s*=", media_html, re.I)
    assert not re.search(r"\son[a-z]+\s*=", bili_js, re.I)
    assert not re.search(r"\son[a-z]+\s*=", colab_js, re.I)
