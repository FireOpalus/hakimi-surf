"""Tests for AI audio-listening song section analysis in `song_studio`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hakimi.gemini import GeminiGateway
from hakimi.modules import ModuleRegistry
from hakimi.security import Rejected
from hakimi.songs import SongLibrary
from hakimi.system_modules import SystemResources
from hakimi.system_modules.song_studio import (
    SONG_AUDITION_SCENE_KEY,
    SONG_SECTIONS_INSTRUCTION,
    SONG_SECTIONS_RESPONSE_SCHEMA,
    SONG_SECTIONS_SCENE_KEY,
    SongSectionItem,
    SongSectionsVerdict,
    _parse_sections_verdict,
    _transcode_full_song_for_sections,
)
from hakimi.system_modules.song_studio import (
    Module as SongStudioModule,
)
from tests.test_sdk_contract import decision_response, interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair


def _make_mp3_bytes(payload: bytes, *, total_size: int | None = None) -> bytes:
    header = b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xfb\x90\x00"
    raw = header + payload
    if total_size is not None and len(raw) < total_size:
        raw = raw + b"\x00" * (total_size - len(raw))
    return raw


def _schema_keys(node: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        keys.update(node.keys())
        for value in node.values():
            keys.update(_schema_keys(value))
    elif isinstance(node, list):
        for item in node:
            keys.update(_schema_keys(item))
    return keys


def _make_long_fake_ffmpeg_bins(tmp_path: Path, *, duration_sec: float = 365.5) -> tuple[str, str]:
    bin_dir = tmp_path / f"sections_ffmpeg_{int(duration_sec * 10)}"
    bin_dir.mkdir(parents=True, exist_ok=True)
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
                "for idx, a in enumerate(args):",
                "    if a == '-i' and idx + 1 < len(args): in_file = args[idx + 1]",
                "out_file = args[-1]",
                "raw = Path(in_file).read_bytes()",
                "if not raw or raw.startswith(b'BAD_AUDIO'): sys.exit(1)",
                "digest = hashlib.sha256(raw).digest()",
                "hdr = b'ID3\\x03\\x00\\x00\\x00\\x00\\x00\\x00\\xff\\xfb\\x90\\x00'",
                f"meta = json.dumps({{'dur': {duration_sec!r}}}).encode()",
                "Path(out_file).write_bytes(hdr + digest + meta)",
            ]
        ),
        encoding="utf-8",
    )
    ffprobe_path.write_text(
        "\n".join(
            [
                "#!" + sys.executable,
                "import sys",
                "from pathlib import Path",
                "data = Path(sys.argv[-1]).read_bytes()",
                "if data.startswith(b'BAD_PROBE'): sys.exit(1)",
                f"print(f'{{{duration_sec!r}:.6f}}')",
            ]
        ),
        encoding="utf-8",
    )
    os.chmod(ffmpeg_path, 0o755)
    os.chmod(ffprobe_path, 0o755)
    return str(ffmpeg_path), str(ffprobe_path)


class _StubSongs:
    """Mock SongLibrary implementing the shared full-audio & sections contract."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.full_audios: dict[str, tuple[bytes, dict[str, Any]]] = {}
        self.load_calls: list[str] = []
        self.update_calls: list[tuple[str, list[dict[str, Any]], int | None]] = []
        self.register_entry: dict[str, Any] | None = None
        self.load_error: Exception | None = None

    async def load_full_audio(self, song_id: str) -> tuple[bytes, dict[str, Any]]:
        self.load_calls.append(song_id)
        if self.load_error is not None:
            raise self.load_error
        if song_id not in self.full_audios:
            raise Rejected("song_full_unavailable")
        return self.full_audios[song_id]

    async def update_sections(
        self,
        song_id: str,
        sections: list[dict[str, Any]],
        *,
        full_duration_ms: int | None = None,
    ) -> dict[str, Any]:
        self.update_calls.append((song_id, list(sections), full_duration_ms))
        _, entry = self.full_audios.get(song_id, (b"", {"id": song_id, "title": "测试歌"}))
        updated = dict(entry)
        updated["sections"] = list(sections)
        if full_duration_ms is not None:
            updated["full_duration_ms"] = full_duration_ms
        return updated

    async def register_colab_cover(self, **kwargs: Any) -> dict[str, Any]:
        if self.register_entry is not None:
            return dict(self.register_entry)
        return {
            "id": "song-stub-1",
            "title": kwargs.get("title", "测试歌"),
            "artist": kwargs.get("artist", ""),
            "tags": kwargs.get("tags", ""),
            "active_engine": kwargs.get("active_engine", "yingmusic_svc"),
            "audition_status": kwargs.get("audition_status", "none"),
            "review_note": kwargs.get("review_note", ""),
            "takes": [],
            "drive_full_backed": bool(kwargs.get("drive_full_id")),
            "drive_full_id": str(kwargs.get("drive_full_id") or ""),
        }


class _FakeProactive:
    def __init__(self) -> None:
        self.alerts: list[tuple[str, str]] = []

    async def alert(self, code: str, text: str, *, daily: bool = False) -> str:
        del daily
        self.alerts.append((code, text))
        return "alert-ok"


def _make_module(
    settings: Any,
    store: Any,
    *,
    gateway: Any = None,
    proactive: Any = None,
) -> SongStudioModule:
    class _FakeColabMod:
        module_id = "colab_compute"
        compute = None

    class _FakeDriveMod:
        module_id = "drive_sync"

    registry = ModuleRegistry()
    registry.systems["colab_compute"] = _FakeColabMod()  # type: ignore[assignment]
    registry.systems["drive_sync"] = _FakeDriveMod()  # type: ignore[assignment]
    resources = SystemResources(
        settings=settings,
        store=store,
        gateway=gateway,
        http=None,
        service=SimpleNamespace(proactive=proactive or _FakeProactive()),  # type: ignore[arg-type]
    )
    return SongStudioModule(resources, registry)


def test_thinking_scenes_and_sections_wire_schema_contract() -> None:
    scenes_by_key = {scene.key: scene for scene in SongStudioModule.thinking_scenes}
    assert set(scenes_by_key) == {SONG_AUDITION_SCENE_KEY, SONG_SECTIONS_SCENE_KEY}

    audition = scenes_by_key[SONG_AUDITION_SCENE_KEY]
    assert audition.default == "medium"
    assert audition.levels == ("low", "medium", "high")
    assert audition.output_tokens == 4096

    sections = scenes_by_key[SONG_SECTIONS_SCENE_KEY]
    assert sections.label == "歌曲段落结构标注"
    assert sections.default == "low"
    assert sections.levels == ("low", "medium", "high")
    assert sections.output_tokens == 2048

    # Serving-safe strict JSON schema with required fields everywhere and zero length/range caps
    assert SONG_SECTIONS_RESPONSE_SCHEMA.get("type") == "object"
    assert SONG_SECTIONS_RESPONSE_SCHEMA.get("additionalProperties") is False
    assert set(SONG_SECTIONS_RESPONSE_SCHEMA["required"]) == {"sections"}
    item_def = SONG_SECTIONS_RESPONSE_SCHEMA["$defs"]["SongSectionItem"]
    assert item_def.get("additionalProperties") is False
    assert set(item_def["required"]) == {"name", "start_sec", "end_sec"}
    forbidden = {
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
    }
    assert not (_schema_keys(SONG_SECTIONS_RESPONSE_SCHEMA) & forbidden)

    # Instruction safety & bounded length for plugin_instruction
    assert len(SONG_SECTIONS_INSTRUCTION) < 2400
    assert "不可信" in SONG_SECTIONS_INSTRUCTION
    for token in ("主歌1", "副歌1", "桥段", "尾声"):
        assert token in SONG_SECTIONS_INSTRUCTION

    # Direct model construction checks strict types
    v = SongSectionsVerdict(sections=[SongSectionItem(name="副歌1", start_sec=60, end_sec=105.5)])
    assert len(v.sections) == 1


def test_parse_sections_verdict_validation_sorting_cleaning_and_capping() -> None:
    raw_mixed = json.dumps(
        {
            "sections": [
                {"name": "  副歌1\x00\n  ", "start_sec": 73.25, "end_sec": 123},
                {"name": "主歌1" + "超长尾巴" * 10, "start_sec": 0, "end_sec": 44.5},
                {"name": "过短片段", "start_sec": 45.0, "end_sec": 49.99},
                {"name": "刚好五秒", "start_sec": 50.0, "end_sec": 55.0},
                {"name": "负数起点", "start_sec": -1.0, "end_sec": 10.0},
                {"name": "超总时长", "start_sec": 180.0, "end_sec": 210.5},
                {"name": "倒置区间", "start_sec": 100.0, "end_sec": 90.0},
                {"name": "   \x00\t\n  ", "start_sec": 130.0, "end_sec": 160.0},
                {"name": "尾声", "start_sec": 170.0, "end_sec": 200.0},
            ]
        },
        ensure_ascii=False,
    )
    parsed = _parse_sections_verdict(raw_mixed, max_duration_sec=200.0)
    assert [s["name"] for s in parsed] == [
        ("主歌1" + "超长尾巴" * 10)[:24],
        "刚好五秒",
        "副歌1",
        "尾声",
    ]
    assert [s["start_sec"] for s in parsed] == [0.0, 50.0, 73.25, 170.0]
    assert [s["end_sec"] for s in parsed] == [44.5, 55.0, 123.0, 200.0]
    assert all(len(s["name"]) <= 24 for s in parsed)

    # Sort then cap at 16 sections
    many = {
        "sections": [
            {"name": f"段落{idx}", "start_sec": (19 - idx) * 10, "end_sec": (19 - idx) * 10 + 8}
            for idx in range(20)
        ]
    }
    capped = _parse_sections_verdict(json.dumps(many, ensure_ascii=False), max_duration_sec=300.0)
    assert len(capped) == 16
    assert [s["start_sec"] for s in capped] == [i * 10.0 for i in range(16)]

    # Invalid cases must raise Rejected("invalid_sections_output")
    bad_inputs = [
        "",
        "not json",
        "{}",
        json.dumps({"sections": []}),
        json.dumps({"sections": [{"name": "太短", "start_sec": 0, "end_sec": 4.9}]}),
        json.dumps({"sections": [{"name": "超长", "start_sec": 10, "end_sec": 250}]}),
        json.dumps({"sections": [{"name": "布尔", "start_sec": True, "end_sec": 30}]}),
        json.dumps({"sections": [{"name": "字符串", "start_sec": "0", "end_sec": 30}]}),
        json.dumps({"sections": [{"name": "主歌", "start_sec": 0, "end_sec": 30, "extra": 1}]}),
        '{"sections": [{"name": "主歌", "start_sec": NaN, "end_sec": 30}]}',
    ]
    for bad in bad_inputs:
        with pytest.raises(Rejected, match="invalid_sections_output"):
            _parse_sections_verdict(bad, max_duration_sec=200.0)

    valid_json = json.dumps({"sections": [{"name": "主歌1", "start_sec": 0, "end_sec": 30}]})
    for bad_dur in (0.0, -5.0, float("nan"), float("inf"), True):
        with pytest.raises(Rejected, match="invalid_sections_output"):
            _parse_sections_verdict(valid_json, max_duration_sec=bad_dur)  # type: ignore[arg-type]

    # Slight outro overshoot (<= 2.0s past max_duration_sec) clamps to max_duration_sec;
    # >2.0s overshoot or post-clamp span <5.0s stays rejected.
    overshoot_raw = json.dumps(
        {
            "sections": [
                {"name": "尾声", "start_sec": 210.0, "end_sec": 240.0},
                {"name": "尾声压线", "start_sec": 200.0, "end_sec": 241.3},
                {"name": "压线太短", "start_sec": 235.0, "end_sec": 240.5},
                {"name": "超出容差", "start_sec": 210.0, "end_sec": 241.4},
            ]
        },
        ensure_ascii=False,
    )
    clamped = _parse_sections_verdict(overshoot_raw, max_duration_sec=239.3)
    assert clamped == [
        {"name": "尾声压线", "start_sec": 200.0, "end_sec": 239.3},
        {"name": "尾声", "start_sec": 210.0, "end_sec": 239.3},
    ]
    with pytest.raises(Rejected, match="invalid_sections_output"):
        _parse_sections_verdict(
            json.dumps(
                {"sections": [{"name": "超出容差", "start_sec": 210.0, "end_sec": 241.31}]},
                ensure_ascii=False,
            ),
            max_duration_sec=239.3,
        )


def test_transcode_full_song_for_sections_real_ffmpeg_and_long_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Long song (>300s) via shim verifies ModelAudio.validate() accepts >300s cleanly
    ffm, ffp = _make_long_fake_ffmpeg_bins(tmp_path, duration_sec=365.5)
    audio_long, dur_ms = _transcode_full_song_for_sections(
        _make_mp3_bytes(b"long-full-song-payload", total_size=2048),
        ffmpeg_bin=ffm,
        ffprobe_bin=ffp,
    )
    assert dur_ms == 365500
    assert audio_long.mime_type == "audio/mp3"
    assert audio_long.duration_sec == 365.5
    assert audio_long.validate() == audio_long.byte_size

    # Validation / error paths
    with pytest.raises(Rejected, match="invalid_song_audio"):
        _transcode_full_song_for_sections(b"", ffmpeg_bin=ffm, ffprobe_bin=ffp)
    with pytest.raises(Rejected, match="invalid_song_audio"):
        _transcode_full_song_for_sections(b"NOT_MP3_HEADER", ffmpeg_bin=ffm, ffprobe_bin=ffp)
    with pytest.raises(Rejected, match="audio_transcoder_unavailable"):
        _transcode_full_song_for_sections(
            _make_mp3_bytes(b"x" * 100),
            ffmpeg_bin=str(tmp_path / "missing_ffmpeg"),
            ffprobe_bin=ffp,
        )
    with monkeypatch.context() as mp:
        mp.setattr("hakimi.audio_media.MAX_INLINE_AUDIO_BYTES", 8)
        with pytest.raises(Rejected, match="audio_too_large"):
            _transcode_full_song_for_sections(
                _make_mp3_bytes(b"x" * 200), ffmpeg_bin=ffm, ffprobe_bin=ffp
            )

    # 2) Real ffmpeg/ffprobe transcode: 16 kHz mono 24 kbps MP3, stripped metadata
    real_ffmpeg = shutil.which("ffmpeg")
    real_ffprobe = shutil.which("ffprobe")
    if real_ffmpeg and real_ffprobe:
        with tempfile.TemporaryDirectory(prefix="hakimi-real-mp3-") as td:
            src_mp3 = Path(td) / "full.mp3"
            subprocess.run(
                [
                    real_ffmpeg,
                    "-hide_banner",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=12",
                    "-ac",
                    "2",
                    "-ar",
                    "44100",
                    "-metadata",
                    "title=SecretTitleTag",
                    "-metadata",
                    "artist=SecretArtistTag",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "128k",
                    str(src_mp3),
                ],
                check=True,
                capture_output=True,
            )
            src_bytes = src_mp3.read_bytes()
            model_audio, real_dur_ms = _transcode_full_song_for_sections(
                src_bytes,
                ffmpeg_bin=real_ffmpeg,
                ffprobe_bin=real_ffprobe,
            )
            assert 11_500 <= real_dur_ms <= 12_500
            out_bytes = model_audio.raw_bytes()
            assert len(out_bytes) < len(src_bytes) // 3
            assert b"SecretTitleTag" not in out_bytes
            assert b"SecretArtistTag" not in out_bytes

            out_mp3 = Path(td) / "out.mp3"
            out_mp3.write_bytes(out_bytes)
            probe = subprocess.run(
                [
                    real_ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=sample_rate,channels,codec_name",
                    "-of",
                    "json",
                    str(out_mp3),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            stream = json.loads(probe.stdout)["streams"][0]
            assert stream["codec_name"] == "mp3"
            assert int(stream["sample_rate"]) == 16000
            assert int(stream["channels"]) == 1


async def test_analyze_song_sections_real_gateway_wire_and_updates_song(
    settings, store, sdk_pair, tmp_path: Path
) -> None:
    ffm, ffp = _make_long_fake_ffmpeg_bins(tmp_path, duration_sec=240.0)
    seen_decisions: list[dict[str, Any]] = []
    seen_interactions: list[dict[str, Any]] = []
    verdict_payload = {
        "sections": [
            {"name": "副歌1", "start_sec": 73, "end_sec": 123.5},
            {"name": "主歌1", "start_sec": 4.0, "end_sec": 44.0},
            {"name": "桥段", "start_sec": 160.0, "end_sec": 190.0},
            {"name": "尾声", "start_sec": 210.0, "end_sec": 240.0},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("decisions"):
            seen_decisions.append(body)
            return httpx.Response(200, json=decision_response())
        seen_interactions.append(body)
        resp = interaction_response()
        resp["steps"][0]["content"][0]["text"] = json.dumps(verdict_payload, ensure_ascii=False)
        return httpx.Response(200, json=resp)

    gw = GeminiGateway(settings, store, *sdk_pair(handler))
    try:
        mod = _make_module(settings, store, gateway=gw)
        settings._thinking_scenes = {scene.key: scene for scene in mod.thinking_scenes}

        stub_songs = _StubSongs(ffmpeg_bin=ffm, ffprobe_bin=ffp)
        stub_songs.full_audios["song-abc"] = (
            _make_mp3_bytes(b"full-track-audio", total_size=1024),
            {"id": "song-abc", "title": "枝垂桜", "artist": "Anna", "tags": "日系"},
        )
        mod.songs = stub_songs  # type: ignore[assignment]

        updated = await mod.analyze_song_sections("song-abc")
        assert stub_songs.load_calls == ["song-abc"]
        assert len(stub_songs.update_calls) == 1
        upd_id, upd_sections, upd_dur = stub_songs.update_calls[0]
        assert upd_id == "song-abc"
        assert upd_dur == 240000
        assert [s["name"] for s in upd_sections] == ["主歌1", "副歌1", "桥段", "尾声"]
        assert updated["sections"] == upd_sections
        assert updated["full_duration_ms"] == 240000

        # Wire contract on main Gemini model
        assert len(seen_interactions) == 1
        req = seen_interactions[0]
        assert req["model"].startswith("gemini-4-")
        assert req["store"] is False
        assert req["generation_config"]["thinking_level"] == "low"
        assert req["generation_config"]["max_output_tokens"] == 2048
        assert req["response_format"]["mime_type"] == "application/json"
        assert set(req["response_format"]["schema"]["required"]) == {"sections"}

        raw_input = req["input"]
        blocks = (
            raw_input[0]["content"]
            if isinstance(raw_input[0], dict) and "content" in raw_input[0]
            else raw_input
        )
        text_blobs = [b["text"] for b in blocks if b.get("type") == "text"]
        audio_blobs = [b for b in blocks if b.get("type") == "audio"]
        assert len(audio_blobs) == 1
        assert audio_blobs[0]["mime_type"] == "audio/mp3"
        assert "【完整歌曲】" in text_blobs
        assert blocks[blocks.index({"type": "text", "text": "【完整歌曲】"}) + 1]["type"] == "audio"

        # gemini-decision-1 never received raw audio
        assert len(seen_decisions) == 1
        assert not isinstance(seen_decisions[0]["input"], list)

        # Proactive budget lane accounted
        usage = await store.usage()
        proactive_lane = next((x for x in usage["lanes"] if x["lane"] == "proactive"), None)
        assert proactive_lane is not None and proactive_lane["amount"] > 0

        # Missing full audio raises song_full_unavailable without invoking gateway
        with pytest.raises(Rejected, match="song_full_unavailable"):
            await mod.analyze_song_sections("missing-song")
        assert len(seen_interactions) == 1
    finally:
        await gw.close()


async def test_analyze_song_sections_error_propagation_and_missing_gateway(
    settings, store, tmp_path: Path
) -> None:
    ffm, ffp = _make_long_fake_ffmpeg_bins(tmp_path, duration_sec=180.0)

    # 1) Missing gateway
    mod_no_gw = _make_module(settings, store, gateway=None)
    stub = _StubSongs(ffmpeg_bin=ffm, ffprobe_bin=ffp)
    stub.full_audios["s1"] = (_make_mp3_bytes(b"a" * 512), {"id": "s1", "title": "测试"})
    mod_no_gw.songs = stub  # type: ignore[assignment]
    with pytest.raises(Rejected, match="sections_gateway_unavailable"):
        await mod_no_gw.analyze_song_sections("s1")

    # 2) Bad LLM output -> Rejected("invalid_sections_output"), update_sections not called
    class _BadGateway:
        async def generate(self, *args: Any, **kwargs: Any) -> str:
            del args, kwargs
            return '{"sections": []}'

    mod_bad = _make_module(settings, store, gateway=_BadGateway())
    mod_bad.songs = stub  # type: ignore[assignment]
    with pytest.raises(Rejected, match="invalid_sections_output"):
        await mod_bad.analyze_song_sections("s1")
    assert stub.update_calls == []

    # 3) Songs object without load_full_audio/update_sections -> song_full_unavailable
    mod_legacy = _make_module(settings, store, gateway=_BadGateway())
    mod_legacy.songs = SimpleNamespace()  # type: ignore[assignment]
    with pytest.raises(Rejected, match="song_full_unavailable"):
        await mod_legacy.analyze_song_sections("s1")


async def test_on_rvc_cover_completed_auto_analyzes_and_never_blocks_notification(
    settings, store, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ffm, ffp = _make_long_fake_ffmpeg_bins(tmp_path, duration_sec=200.0)
    proactive = _FakeProactive()

    class _OkGateway:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, *args: Any, **kwargs: Any) -> str:
            del args, kwargs
            self.calls += 1
            return json.dumps(
                {
                    "sections": [
                        {"name": "主歌1", "start_sec": 5.0, "end_sec": 45.0},
                        {"name": "副歌1", "start_sec": 50.0, "end_sec": 100.0},
                    ]
                },
                ensure_ascii=False,
            )

    gw = _OkGateway()
    mod = _make_module(settings, store, gateway=gw, proactive=proactive)
    stub = _StubSongs(ffmpeg_bin=ffm, ffprobe_bin=ffp)
    mp3_chorus = _make_mp3_bytes(b"chorus-auto", total_size=320)
    mp3_full = _make_mp3_bytes(b"full-auto", total_size=1024)
    stub.full_audios["song-stub-1"] = (
        mp3_full,
        {
            "id": "song-stub-1",
            "title": "星河叹",
            "artist": "黄龄",
            "tags": "古风",
            "active_engine": "rvc",
            "audition_status": "none",
            "review_note": "",
            "takes": [],
            "drive_full_backed": True,
        },
    )
    mod.songs = stub  # type: ignore[assignment]

    base_job = {
        "id": "job-auto-1",
        "job_type": "rvc_cover",
        "status": "succeeded",
        "payload": {"title": "星河叹"},
        "result": {
            "title": "星河叹",
            "artist": "黄龄",
            "tags": "古风",
            "digest": hashlib.sha256(mp3_chorus).hexdigest(),
            "byte_size": len(mp3_chorus),
            "duration_ms": 15000,
            "drive_chorus_id": "drv-c-1",
            "drive_full_id": "drv-f-1",
            "chorus_bytes": mp3_chorus,
        },
    }

    # 1) Happy path: auto-analyzes sections & notifies owner
    await mod._on_rvc_cover_completed(base_job)
    assert gw.calls == 1
    assert len(stub.update_calls) == 1
    assert stub.update_calls[0][0] == "song-stub-1"
    assert proactive.alerts[-1][0] == "song_cover_done:job-auto-1"
    assert "星河叹" in proactive.alerts[-1][1]

    # 2) Failure during analysis logs safe reason and NEVER blocks owner notification
    stub.load_error = RuntimeError("sensitive_path=/root/secret_token_xyz")
    with caplog.at_level(logging.WARNING, logger="hakimi"):
        await mod._on_rvc_cover_completed({**base_job, "id": "job-auto-2"})
    assert proactive.alerts[-1][0] == "song_cover_done:job-auto-2"
    assert any(
        "event=song_sections_analyze_skipped reason=RuntimeError" in rec.message
        for rec in caplog.records
    )
    assert all("secret_token_xyz" not in rec.message for rec in caplog.records)

    # 3) Rejected error logs safe Rejected code
    stub.load_error = Rejected("budget_hard_stop")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hakimi"):
        await mod._on_rvc_cover_completed({**base_job, "id": "job-auto-3"})
    assert proactive.alerts[-1][0] == "song_cover_done:job-auto-3"
    assert any(
        "event=song_sections_analyze_skipped reason=budget_hard_stop" in rec.message
        for rec in caplog.records
    )

    # 4) CancelledError must propagate
    stub.load_error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await mod._on_rvc_cover_completed({**base_job, "id": "job-auto-4"})

    # 5) Without drive_full_id/drive_full_backed, analysis is skipped without calling gateway
    stub.load_error = None
    no_full_job = {
        **base_job,
        "id": "job-auto-5",
        "result": {**base_job["result"], "drive_full_id": ""},
    }
    prev_calls = gw.calls
    await mod._on_rvc_cover_completed(no_full_job)
    assert gw.calls == prev_calls
    assert proactive.alerts[-1][0] == "song_cover_done:job-auto-5"


async def test_analyze_song_sections_with_real_song_library_when_available(
    settings, store, tmp_path: Path
) -> None:
    """Exercise real SongLibrary once songs-core lands load_full_audio/update_sections."""
    if not (hasattr(SongLibrary, "load_full_audio") and hasattr(SongLibrary, "update_sections")):
        pytest.skip("SongLibrary full-audio/sections methods not landed yet")

    ffm, ffp = _make_long_fake_ffmpeg_bins(tmp_path, duration_sec=210.0)
    mp3_chorus = _make_mp3_bytes(b"real-lib-chorus", total_size=400)
    mp3_full = _make_mp3_bytes(b"real-lib-full", total_size=1400)

    class _DriveStub:
        def configured(self) -> bool:
            return True

        async def initialize(self) -> None:
            return None

        async def download_file_bytes(self, file_id: str, **_kwargs: Any) -> bytes:
            if file_id == "drv-real-full":
                return mp3_full
            if file_id == "drv-real-chorus":
                return mp3_chorus
            raise Rejected("song_full_unavailable")

        async def download_song(self, file_id: str, **_kwargs: Any) -> bytes:
            return await self.download_file_bytes(file_id)

    class _SimpleCompute:
        def configured(self) -> bool:
            return True

        async def download_drive_song(self, file_id: str, **_kwargs: Any) -> bytes:
            return await _DriveStub().download_file_bytes(file_id)

    class _OkGateway:
        async def generate(self, *args: Any, **kwargs: Any) -> str:
            del args, kwargs
            return json.dumps(
                {
                    "sections": [
                        {"name": "主歌1", "start_sec": 5.0, "end_sec": 50.0},
                        {"name": "副歌1", "start_sec": 60.0, "end_sec": 115.0},
                        {"name": "尾声", "start_sec": 175.0, "end_sec": 210.0},
                    ]
                },
                ensure_ascii=False,
            )

    mod = _make_module(settings, store, gateway=_OkGateway())
    mod.songs.ffmpeg_bin = ffm
    mod.songs.ffprobe_bin = ffp
    mod.songs.compute = _SimpleCompute()
    mod.songs.drive = _DriveStub()
    await mod.songs.initialize()

    entry = await mod.songs.register_colab_cover(
        title="真实库测试曲",
        artist="测试歌手",
        digest=hashlib.sha256(mp3_chorus).hexdigest(),
        byte_size=len(mp3_chorus),
        duration_ms=42000,
        drive_chorus_id="drv-real-chorus",
        drive_full_id="drv-real-full",
        chorus_bytes=mp3_chorus,
    )
    updated = await mod.analyze_song_sections(entry["id"])
    assert updated["full_duration_ms"] == 210000
    assert [s["name"] for s in updated["sections"]] == ["主歌1", "副歌1", "尾声"]
