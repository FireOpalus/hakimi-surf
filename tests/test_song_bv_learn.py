"""Tests for BV/URL candidate_id direct-fetch song learning and hakimi_sing.wav priority."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.security import Rejected
from hakimi.song_drive import SongDriveStore, _ref_voice_priority
from hakimi.song_schemas import (
    MAX_LEARN_UPLOAD_BYTES,
    normalize_song_source_candidate,
    parse_learn_song_source,
    validate_rvc_cover_payload,
)
from hakimi.songs import SongLibrary
from hakimi.songs import normalize_song_source_candidate as songs_normalize_candidate
from hakimi_plugin_sdk import ToolCallResult
from tests.fakes import FakeGateway
from tests.test_song_drive import _FakeGoogleDriveServer, _write_oauth_json

ADMIN_TOKEN = "song-bv-learn-test-admin-token-never-live"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_colab_jobs_rvc():
    if "colab_jobs" not in sys.modules:
        pkg_dir = REPO_ROOT / "scripts" / "colab_jobs"
        spec = importlib.util.spec_from_file_location(
            "colab_jobs",
            pkg_dir / "__init__.py",
            submodule_search_locations=[str(pkg_dir)],
        )
        assert spec is not None and spec.loader is not None
        pkg = importlib.util.module_from_spec(spec)
        sys.modules["colab_jobs"] = pkg
        spec.loader.exec_module(pkg)
    return sys.modules["colab_jobs"].rvc


class _FakeColabCompute:
    def __init__(self, *, is_configured: bool = True) -> None:
        self._configured = is_configured
        self.inbox_uploads: list[tuple[str, bytes, str]] = []
        self.submitted_jobs: list[tuple[str, dict[str, Any], str]] = []

    def configured(self) -> bool:
        return self._configured

    async def upload_drive_inbox(
        self, filename: str, raw: bytes, *, mime_type: str = "application/octet-stream"
    ) -> dict[str, Any]:
        self.inbox_uploads.append((filename, raw, mime_type))
        return {
            "file_id": f"inbox-bv-{len(self.inbox_uploads)}",
            "name": filename,
            "size": len(raw),
        }

    async def submit_job(
        self,
        job_type: str,
        payload: dict[str, Any],
        *,
        requester: str = "owner",
        gpu: str | None = None,
    ) -> dict[str, Any]:
        validated = validate_rvc_cover_payload(payload)
        self.submitted_jobs.append((job_type, validated, requester))
        return {
            "id": f"job-bv-{len(self.submitted_jobs)}",
            "job_type": job_type,
            "status": "queued",
            "payload": validated,
            "preferred_gpu": gpu or "L4",
        }


class _RecordingSongFinderBus:
    def __init__(self, *, online: bool = True) -> None:
        self.online = online
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def has_tool(self, plugin_id: str, action_name: str, *, require_enabled: bool = True) -> bool:
        del require_enabled
        return (
            self.online
            and plugin_id == "song_finder"
            and action_name in {"song_finder.fetch_source", "song_finder.search"}
        )

    async def invoke_tool(
        self,
        plugin_id: str,
        action_name: str,
        args: dict[str, Any],
        **_kwargs: Any,
    ) -> ToolCallResult:
        self.calls.append((plugin_id, action_name, dict(args)))
        if action_name != "song_finder.fetch_source":
            raise AssertionError(f"unexpected action invoked: {action_name}")
        cid = str(args.get("candidate_id") or "")
        provider = "youtube" if cid.startswith("youtube:") else "bilibili_public"
        raw = f"AUDIO:{cid or args.get('title')}".encode()
        return ToolCallResult(
            data={
                "provider": provider,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "filename": f"{args.get('title') or 'track'}.m4a",
            },
            blob=raw,
            blob_mime_type="audio/mp4",
            blob_filename=f"{args.get('title') or 'track'}.m4a",
        )


def test_normalize_song_source_candidate_valid_and_reexport() -> None:
    assert songs_normalize_candidate is normalize_song_source_candidate

    assert normalize_song_source_candidate(None) == ""
    assert normalize_song_source_candidate("") == ""
    assert normalize_song_source_candidate("   ") == ""

    cases = [
        ("bilibili_public:BV1oG4y1U77G", "bilibili_public:BV1oG4y1U77G"),
        ("  bilibili_public:BV1oG4y1U77G  ", "bilibili_public:BV1oG4y1U77G"),
        ("youtube:dQw4w9WgXcQ", "youtube:dQw4w9WgXcQ"),
        ("youtube:abc_123-XYZ", "youtube:abc_123-XYZ"),
        ("BV1oG4y1U77G", "bilibili_public:BV1oG4y1U77G"),
        ("  BV1oG4y1U77G  ", "bilibili_public:BV1oG4y1U77G"),
        (
            "https://www.bilibili.com/video/BV1oG4y1U77G",
            "bilibili_public:BV1oG4y1U77G",
        ),
        (
            "http://bilibili.com/video/BV1oG4y1U77G/",
            "bilibili_public:BV1oG4y1U77G",
        ),
        (
            "https://m.bilibili.com/video/BV1oG4y1U77G?spm_id_from=333.337&p=2#reply",
            "bilibili_public:BV1oG4y1U77G",
        ),
        (
            "HTTPS://WWW.BILIBILI.COM/video/BV1oG4y1U77G/extra?a=1",
            "bilibili_public:BV1oG4y1U77G",
        ),
        (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "youtube:dQw4w9WgXcQ",
        ),
        (
            "https://m.youtube.com/watch?list=PL123&v=dQw4w9WgXcQ&t=42s",
            "youtube:dQw4w9WgXcQ",
        ),
        (
            "https://music.youtube.com/watch?v=abc_123-XYZ&si=foo#frag",
            "youtube:abc_123-XYZ",
        ),
        (
            "http://youtube.com/watch?v=dQw4w9WgXcQ",
            "youtube:dQw4w9WgXcQ",
        ),
        (
            "https://youtu.be/dQw4w9WgXcQ",
            "youtube:dQw4w9WgXcQ",
        ),
        (
            "https://youtu.be/dQw4w9WgXcQ/?si=xyz&t=10#top",
            "youtube:dQw4w9WgXcQ",
        ),
    ]
    for raw, expected in cases:
        assert normalize_song_source_candidate(raw) == expected, raw


@pytest.mark.parametrize(
    "bad",
    [
        123,
        True,
        ["BV1oG4y1U77G"],
        {"candidate_id": "BV1oG4y1U77G"},
        "\n",
        "\r\n",
        "\t",
        "BV1oG4y1U77G\n",
        "BV1oG4y1U77G\r",
        "BV1oG4y1U77G\x00",
        "BV1oG4y1U77G\x07",
        "BV1oG4y1U77G\x7f",
        "BV1oG4y1U77G\u2028",
        " " * 241,
        "https://www.bilibili.com/video/BV1oG4y1U77G?" + "a" * 210,
        "BV1oG4y1U77G extra",
        "https://www.bilibili.com/video/BV1oG4y1U77G extra",
        "bv1oG4y1U77G",  # lowercase bv
        "BV1oG4y1U77",  # too short (9 chars after BV)
        "BV1oG4y1U77GX",  # too long (11 chars after BV)
        "BV10G4y1U77G",  # Base58 excludes 0
        "BV1OG4y1U77G",  # Base58 excludes O
        "BV1IG4y1U77G",  # Base58 excludes I
        "BV1lG4y1U77G",  # Base58 excludes l
        "bilibili_public:INVALID",
        "youtube:short",
        "youtube:too_long_1234",
        "spotify:12345678901",
        "https://b23.tv/abc1234",
        "https://evil.com/video/BV1oG4y1U77G",
        "https://www.bilibili.com.evil.com/video/BV1oG4y1U77G",
        "https://user:pass@www.bilibili.com/video/BV1oG4y1U77G",
        "https://www.bilibili.com/video/BV1oG4y1U77GEXTRA",
        "https://www.bilibili.com/video/av170001",
        "https://www.youtube.com/watch?foo_v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQEXTRA",
        "https://www.youtube.com/watch?a=1#v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&v=other123456",
        "https://youtu.be/dQw4w9WgXcQEXTRA",
        "https://youtu.be/dQw4w9WgXcQ/extra",
        "ftp://www.bilibili.com/video/BV1oG4y1U77G",
        "file:///etc/passwd",
        "http://[::1",
    ],
)
def test_normalize_song_source_candidate_rejects_invalid(bad: Any) -> None:
    with pytest.raises(Rejected, match="invalid_song_source"):
        normalize_song_source_candidate(bad)


def test_parse_learn_song_source_with_candidate_id() -> None:
    # Backward-compatible call without candidate_id
    parsed_default = parse_learn_song_source(
        clean_title="晴天",
        audio_bytes=None,
        audio_filename="",
        inbox_filename="",
        inbox_file_id="",
        auto_search=True,
        max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
    )
    assert parsed_default.candidate_id == ""

    # Candidate counts as explicit source even when auto_search=False
    parsed_bv = parse_learn_song_source(
        clean_title="日落大道",
        audio_bytes=None,
        audio_filename="",
        inbox_filename="",
        inbox_file_id="",
        candidate_id="BV1oG4y1U77G",
        auto_search=False,
        max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
    )
    assert parsed_bv.prepared_upload is None
    assert parsed_bv.candidate_id == "bilibili_public:BV1oG4y1U77G"

    # YouTube URL normalized with auto_search=False
    parsed_yt = parse_learn_song_source(
        clean_title="Never Gonna Give You Up",
        audio_bytes=None,
        audio_filename="",
        inbox_filename="",
        inbox_file_id="",
        candidate_id="https://youtu.be/dQw4w9WgXcQ",
        auto_search=False,
        max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
    )
    assert parsed_yt.candidate_id == "youtube:dQw4w9WgXcQ"

    # Empty candidate + auto_search=False still requires explicit source
    with pytest.raises(Rejected, match="song_source_required"):
        parse_learn_song_source(
            clean_title="日落大道",
            audio_bytes=None,
            audio_filename="",
            inbox_filename="",
            inbox_file_id="",
            candidate_id="",
            auto_search=False,
            max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
        )

    # Invalid candidate rejected even if auto_search=True or audio_bytes supplied
    with pytest.raises(Rejected, match="invalid_song_source"):
        parse_learn_song_source(
            clean_title="日落大道",
            audio_bytes=None,
            audio_filename="",
            inbox_filename="",
            inbox_file_id="",
            candidate_id="https://b23.tv/bad",
            auto_search=True,
            max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
        )
    with pytest.raises(Rejected, match="invalid_song_source"):
        parse_learn_song_source(
            clean_title="日落大道",
            audio_bytes=b"BYTES",
            audio_filename="a.mp3",
            inbox_filename="",
            inbox_file_id="",
            candidate_id="not-a-bv",
            auto_search=False,
            max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
        )


async def test_request_learn_song_direct_candidate_fetch_and_auto_search_preserved(store) -> None:
    compute = _FakeColabCompute(is_configured=True)
    finder_bus = _RecordingSongFinderBus(online=True)
    lib = SongLibrary(store, compute=compute, plugin_bus=finder_bus)
    await lib.initialize()

    # 1) Bare BVID with auto_search=False -> direct candidate fetch -> inbox -> Colab
    job1 = await lib.request_learn_song(
        "日落大道",
        artist="梁博",
        candidate_id="BV1oG4y1U77G",
        auto_search=False,
    )
    assert job1["job_type"] == "rvc_cover"
    assert len(finder_bus.calls) == 1
    assert finder_bus.calls[-1][1] == "song_finder.fetch_source"
    assert finder_bus.calls[-1][2]["candidate_id"] == "bilibili_public:BV1oG4y1U77G"
    assert len(compute.inbox_uploads) == 1
    _, p1, _ = compute.submitted_jobs[-1]
    assert p1["inbox_file_id"] == "inbox-bv-1"
    assert p1["inbox_filename"] == "日落大道.m4a"
    assert p1["auto_search"] is False
    assert "candidate_id" not in p1

    # 2) Bilibili video URL
    await lib.request_learn_song(
        "晴天",
        candidate_id="https://www.bilibili.com/video/BV1oG4y1U77G?p=1",
        auto_search=False,
    )
    assert finder_bus.calls[-1][2]["candidate_id"] == "bilibili_public:BV1oG4y1U77G"
    _, p2, _ = compute.submitted_jobs[-1]
    assert p2["inbox_file_id"] == "inbox-bv-2"
    assert p2["auto_search"] is False

    # 3) YouTube watch URL
    await lib.request_learn_song(
        "Demo Track",
        candidate_id="https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=5",
        auto_search=False,
    )
    assert finder_bus.calls[-1][2]["candidate_id"] == "youtube:dQw4w9WgXcQ"
    _, p3, _ = compute.submitted_jobs[-1]
    assert p3["inbox_file_id"] == "inbox-bv-3"
    assert p3["auto_search"] is False

    # 4) Auto-search without candidate_id remains untouched (no candidate_id arg sent)
    await lib.request_learn_song("夜曲", artist="周杰伦", auto_search=True)
    assert "candidate_id" not in finder_bus.calls[-1][2]
    _, p4, _ = compute.submitted_jobs[-1]
    assert p4["inbox_file_id"] == "inbox-bv-4"
    assert p4["auto_search"] is False

    # 5) Explicit inbox_filename takes precedence over candidate_id without calling song_finder
    prev_finder_calls = len(finder_bus.calls)
    await lib.request_learn_song(
        "稻香",
        inbox_filename="daoxiang.flac",
        candidate_id="BV1oG4y1U77G",
        auto_search=False,
    )
    assert len(finder_bus.calls) == prev_finder_calls
    assert compute.submitted_jobs[-1][1]["inbox_filename"] == "daoxiang.flac"

    # 6) Invalid candidate fails fast without calling song_finder or submitting Colab job
    prev_jobs = len(compute.submitted_jobs)
    with pytest.raises(Rejected, match="invalid_song_source"):
        await lib.request_learn_song("坏源", candidate_id="https://evil.com/BV1oG4y1U77G")
    assert len(finder_bus.calls) == prev_finder_calls
    assert len(compute.submitted_jobs) == prev_jobs

    # 7) Offline song_finder rejects cleanly without submitting Colab job
    finder_bus.online = False
    with pytest.raises(Rejected, match="song_finder_remote_unavailable"):
        await lib.request_learn_song("离线BV", candidate_id="BV1oG4y1U77G", auto_search=False)
    assert len(compute.submitted_jobs) == prev_jobs


async def test_admin_learn_endpoint_candidate_id_and_source_bvid_e2e(
    settings, tmp_path: Path
) -> None:
    oauth = _write_oauth_json(tmp_path / "roaming-oauth.json")
    s = settings.model_copy(
        update={
            "data_dir": tmp_path / "admin_bv_learn",
            "song_drive_oauth_file": oauth,
            "admin_token": SecretStr(ADMIN_TOKEN),
            "colab_worker_url": "http://127.0.0.1:12146",
            "colab_worker_token": SecretStr("test-colab-worker-token-never-live"),
        }
    )
    srv = _FakeGoogleDriveServer()
    srv.add_file("ref_sing", name="hakimi_sing.wav", parent_id=srv.models_id, data=b"SING_WAV")
    srv.add_file("ref_old", name="hakimi_ref.wav", parent_id=srv.models_id, data=b"REF_WAV")
    finder_bus = _RecordingSongFinderBus(online=True)

    async with srv.client() as http:
        app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
        async with app.router.lifespan_context(app):
            svc = app.state.service
            svc.songs.drive._injected_http = http
            svc.songs.plugin_bus = finder_bus

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:12141",
                headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
            ) as client:
                # 1) Invalid source_bvid -> HTTP 400 invalid_song_source (no rate limit consumed)
                bad_resp = await client.post(
                    "/admin/api/songs/learn",
                    json={
                        "title": "坏链接测试",
                        "source_bvid": "https://b23.tv/short",
                        "auto_search": False,
                    },
                )
                assert bad_resp.status_code == 400
                assert bad_resp.json()["detail"] == "invalid_song_source"
                assert len(finder_bus.calls) == 0

                # 2) source_bvid with auto_search=False -> direct fetch -> inbox -> queued job
                ok_bvid = await client.post(
                    "/admin/api/songs/learn",
                    json={
                        "title": "日落大道",
                        "artist": "梁博",
                        "source_bvid": "BV1oG4y1U77G",
                        "auto_search": False,
                    },
                )
                assert ok_bvid.status_code == 200, ok_bvid.text
                body1 = ok_bvid.json()
                assert body1["status"] == "queued"
                assert finder_bus.calls[-1][2]["candidate_id"] == "bilibili_public:BV1oG4y1U77G"
                assert body1["payload"]["auto_search"] is False
                assert body1["payload"]["inbox_file_id"]
                assert body1["payload"]["ref_voice"] == "hakimi_sing.wav"
                assert body1["payload"]["ref_audio_file_id"] == "ref_sing"

                # 3) candidate_id takes precedence over source_bvid; YouTube URL supported
                ok_cand = await client.post(
                    "/admin/api/songs/learn",
                    json={
                        "title": "YT直抓曲",
                        "candidate_id": "https://youtu.be/dQw4w9WgXcQ",
                        "source_bvid": "BV1oG4y1U77G",
                        "auto_search": False,
                    },
                )
                assert ok_cand.status_code == 200, ok_cand.text
                assert finder_bus.calls[-1][2]["candidate_id"] == "youtube:dQw4w9WgXcQ"

                # 4) Whitespace-only candidate_id falls back to source_bvid
                ok_ws = await client.post(
                    "/admin/api/songs/learn",
                    json={
                        "title": "回退BV曲",
                        "candidate_id": "   ",
                        "source_bvid": "https://m.bilibili.com/video/BV1oG4y1U77G",
                        "auto_search": False,
                    },
                )
                assert ok_ws.status_code == 200, ok_ws.text
                assert finder_bus.calls[-1][2]["candidate_id"] == "bilibili_public:BV1oG4y1U77G"


async def test_song_drive_ref_voice_priority_prefers_hakimi_sing_over_hakimi_ref(
    settings, store, tmp_path: Path
) -> None:
    # Exact tier mapping
    assert _ref_voice_priority("hakimi_sing.wav") == 0
    assert _ref_voice_priority("HAKIMI_SING.WAV") == 0
    assert _ref_voice_priority("hakimi_sing_v2.wav") == 1
    assert _ref_voice_priority("hakimi_sing_clean.flac") == 2
    assert _ref_voice_priority("hakimi_ref.wav") == 3
    assert _ref_voice_priority("hakimi_ref_22s.wav") == 4
    assert _ref_voice_priority("hakimi_ref_22s.mp3") == 5
    assert _ref_voice_priority("custom_voice.wav") == 6

    oauth = _write_oauth_json(tmp_path / "roaming-oauth.json")
    s = settings.model_copy(
        update={
            "data_dir": tmp_path / "sing_priority_data",
            "song_drive_oauth_file": oauth,
        }
    )
    srv = _FakeGoogleDriveServer()
    srv.add_file("ref_custom", name="other.wav", parent_id=srv.models_id, data=b"OTHER")
    srv.add_file("ref_old_mp3", name="hakimi_ref_old.mp3", parent_id=srv.models_id, data=b"RM")
    srv.add_file("ref_old_wav", name="hakimi_ref_22s.wav", parent_id=srv.models_id, data=b"RW")
    srv.add_file("ref_exact", name="hakimi_ref.wav", parent_id=srv.models_id, data=b"R0")

    async with srv.client() as http:
        drive = SongDriveStore(s, store, http=http)
        await drive.initialize()

        # When only hakimi_ref* exists, hakimi_ref.wav still resolves as default
        assert (await drive.resolve_ref_voice())["name"] == "hakimi_ref.wav"

        # hakimi_sing* (non-wav) beats hakimi_ref.wav
        srv.add_file("sing_flac", name="hakimi_sing_v1.flac", parent_id=srv.models_id, data=b"SF")
        assert (await drive.resolve_ref_voice())["name"] == "hakimi_sing_v1.flac"

        # hakimi_sing*.wav beats hakimi_sing*.flac
        srv.add_file("sing_v2", name="hakimi_sing_v2.wav", parent_id=srv.models_id, data=b"SW")
        assert (await drive.resolve_ref_voice())["name"] == "hakimi_sing_v2.wav"

        # Exact hakimi_sing.wav beats everything
        srv.add_file("sing_exact", name="hakimi_sing.wav", parent_id=srv.models_id, data=b"S0")
        assets = await drive.list_models_assets()
        assert assets["default_ref_voice"] == "hakimi_sing.wav"
        by_name = {v["name"]: v for v in assets["ref_voices"]}
        assert by_name["hakimi_sing.wav"]["default"] is True
        assert by_name["hakimi_ref.wav"]["default"] is False
        assert (await drive.resolve_ref_voice())["id"] == "sing_exact"


def test_colab_rvc_find_local_ref_voice_priority(tmp_path: Path) -> None:
    rvc_mod = _load_colab_jobs_rvc()
    find_ref = rvc_mod._find_local_ref_voice

    model_dir = tmp_path / "models"
    model_dir.mkdir()
    assert find_ref(model_dir, "", "hakimi") is None

    # 1) Arbitrary audio picks newest by mtime
    old_other = model_dir / "a_other.mp3"
    new_other = model_dir / "b_other.wav"
    old_other.write_bytes(b"OLD")
    new_other.write_bytes(b"NEW")
    os.utime(old_other, (1000, 1000))
    os.utime(new_other, (2000, 2000))
    assert find_ref(model_dir, "", "hakimi") == new_other

    # 2) hakimi_ref* (non-wav) beats arbitrary audio
    ref_mp3 = model_dir / "hakimi_ref_alt.mp3"
    ref_mp3.write_bytes(b"RM")
    assert find_ref(model_dir, "", "hakimi") == ref_mp3

    # 3) hakimi_ref*.wav beats hakimi_ref*.mp3
    ref_var_wav = model_dir / "hakimi_ref_22s.wav"
    ref_var_wav.write_bytes(b"RW")
    assert find_ref(model_dir, "", "hakimi") == ref_var_wav

    # 4) hakimi_ref.wav beats hakimi_ref_22s.wav
    ref_exact = model_dir / "hakimi_ref.wav"
    ref_exact.write_bytes(b"R0")
    assert find_ref(model_dir, "", "hakimi") == ref_exact

    # 5) hakimi_sing* (non-wav) beats hakimi_ref.wav
    sing_flac = model_dir / "hakimi_sing_alt.flac"
    sing_flac.write_bytes(b"SF")
    assert find_ref(model_dir, "", "hakimi") == sing_flac

    # 6) hakimi_sing*.wav beats hakimi_sing*.flac
    sing_var_wav = model_dir / "hakimi_sing_22s.wav"
    sing_var_wav.write_bytes(b"SW")
    assert find_ref(model_dir, "", "hakimi") == sing_var_wav

    # 7) hakimi_sing.wav in ref_voices subdir beats hakimi_sing_22s.wav in root
    ref_voices_dir = model_dir / "ref_voices"
    ref_voices_dir.mkdir()
    sing_sub_exact = ref_voices_dir / "hakimi_sing.wav"
    sing_sub_exact.write_bytes(b"S_SUB")
    assert find_ref(model_dir, "", "hakimi") == sing_sub_exact

    # 8) hakimi_sing.wav in model_dir root beats ref_voices/hakimi_sing.wav
    sing_exact = model_dir / "hakimi_sing.wav"
    sing_exact.write_bytes(b"S0")
    assert find_ref(model_dir, "", "hakimi") == sing_exact

    # 9) Explicit ref_voice still selects the requested file
    assert find_ref(model_dir, "hakimi_ref.wav", "hakimi") == ref_exact


async def test_song_remote_artist_to_pure_title_fallback(store) -> None:
    """When `title + artist` yields source_not_found / empty results, retry once with pure title."""

    class _FallbackBus:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.fetch_mode = "artist_miss"
            self.search_mode = "artist_miss"

        def has_tool(
            self, plugin_id: str, action_name: str, *, require_enabled: bool = True
        ) -> bool:
            del require_enabled
            return plugin_id == "song_finder" and action_name in {
                "song_finder.fetch_source",
                "song_finder.search",
            }

        async def invoke_tool(
            self,
            plugin_id: str,
            action_name: str,
            args: dict[str, Any],
            **_kwargs: Any,
        ) -> ToolCallResult:
            del plugin_id
            self.calls.append((action_name, dict(args)))
            if action_name == "song_finder.fetch_source":
                if self.fetch_mode == "cooldown":
                    raise Rejected("all_providers_in_cooldown")
                if self.fetch_mode == "artist_miss" and args.get("artist"):
                    raise Rejected("source_not_found")
                raw = b"PURE_TITLE_AUDIO"
                return ToolCallResult(
                    data={
                        "provider": "bilibili_public",
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "filename": "枝垂樱.m4a",
                    },
                    blob=raw,
                    blob_mime_type="audio/mp4",
                    blob_filename="枝垂樱.m4a",
                )
            if action_name == "song_finder.search":
                if self.search_mode == "already_tried":
                    return ToolCallResult(
                        data={
                            "candidates": [],
                            "provider_used": "",
                            "skipped_providers": {"bilibili_public": "no_clean_candidates"},
                            "fallback_attempted": True,
                        }
                    )
                if self.search_mode == "artist_miss" and args.get("artist"):
                    return ToolCallResult(
                        data={
                            "candidates": [],
                            "provider_used": "",
                            "skipped_providers": {"bilibili_public": "no_clean_candidates"},
                        }
                    )
                return ToolCallResult(
                    data={
                        "candidates": [
                            {
                                "candidate_id": "bilibili_public:BV1cZRXBdERz",
                                "provider": "bilibili_public",
                                "title": "Anna《枝垂桜》Hi-Res无损音质双语字幕MV",
                                "uploader": "MusicUp",
                                "duration_sec": 211.0,
                                "url": "https://www.bilibili.com/video/BV1cZRXBdERz",
                                "score": 4.0,
                            }
                        ],
                        "provider_used": "bilibili_public",
                        "skipped_providers": {},
                    }
                )
            raise AssertionError(f"unexpected action: {action_name}")

    compute = _FakeColabCompute(is_configured=True)
    bus = _FallbackBus()
    lib = SongLibrary(store, compute=compute, plugin_bus=bus)
    await lib.initialize()

    # 1) fetch_source: artist+title fails with source_not_found -> retries pure title with artist=""
    job = await lib.request_learn_song("枝垂樱", artist="Anna", auto_search=True)
    assert job["status"] == "queued"
    assert len(bus.calls) == 2
    assert bus.calls[0][1]["artist"] == "Anna"
    assert bus.calls[1][1]["artist"] == ""
    assert bus.calls[1][1]["query"] == "枝垂樱"

    # 2) fetch_source: cooldown error does NOT retry
    bus.calls.clear()
    bus.fetch_mode = "cooldown"
    with pytest.raises(Rejected, match="all_providers_in_cooldown"):
        await lib.request_learn_song("枝垂樱", artist="Anna", auto_search=True)
    assert len(bus.calls) == 1

    # 3) search: empty candidates with artist -> retries pure title once
    bus.calls.clear()
    res = await lib.search_remote_sources("枝垂樱", title="枝垂樱", artist="Anna")
    assert len(bus.calls) == 2
    assert bus.calls[0][1]["artist"] == "Anna"
    assert bus.calls[1][1]["artist"] == ""
    assert bus.calls[1][1]["query"] == "枝垂樱"
    assert res["candidates"][0]["candidate_id"] == "bilibili_public:BV1cZRXBdERz"

    # 4) search: if remote plugin already reported fallback_attempted=True, do NOT double retry
    bus.calls.clear()
    bus.search_mode = "already_tried"
    res2 = await lib.search_remote_sources("冷门曲", title="冷门曲", artist="某歌手")
    assert len(bus.calls) == 1
    assert res2["candidates"] == []
