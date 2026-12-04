"""Tests for song section annotations, full-track caching, ffmpeg slicing, and admin routes."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.security import Rejected
from hakimi.song_media import probe_audio_duration_ms, slice_song_clip
from hakimi.song_schemas import (
    MAX_FULL_SONG_BYTES,
    MAX_SECTION_NAME_CHARS,
    MAX_SONG_SECTIONS,
    match_song_section,
    normalize_song_sections,
    parse_sing_segment,
)
from hakimi.songs import SongLibrary
from tests.fakes import FakeGateway

ADMIN_TOKEN = "song-sections-admin-test-token-never-live"
HAS_REAL_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_stub_mp3(seed: bytes, *, size: int | None = None) -> bytes:
    header = b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xfb\x90\x00"
    if size is not None:
        if size <= len(header):
            raise ValueError("size must exceed header length")
        pad_unit = seed or b"X"
        body = (pad_unit * ((size - len(header)) // len(pad_unit) + 1))[: size - len(header)]
        return header + body
    return header + seed * 32


@pytest.fixture(scope="module")
def real_mp3_samples(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    """Generate compact real MP3 test fixtures once per module via ffmpeg."""
    if not HAS_REAL_FFMPEG:
        return {}
    tmp = tmp_path_factory.mktemp("song_mp3_samples")
    samples: dict[str, bytes] = {}
    for key, dur_sec, freq in (
        ("chorus_10s", 10, 440),
        ("full_65s", 65, 523),
        ("full_25s", 25, 330),
    ):
        out = tmp / f"{key}.mp3"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:duration={dur_sec}",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "64k",
                str(out),
            ],
            check=True,
            timeout=30,
        )
        samples[key] = out.read_bytes()
    return samples


class _StubDrive:
    def __init__(self, files: dict[str, bytes], *, delay_sec: float = 0.0) -> None:
        self.files = dict(files)
        self.delay_sec = delay_sec
        self.download_calls: list[tuple[str, int | None]] = []

    def configured(self) -> bool:
        return True

    async def download_song(self, file_id: str, max_bytes: int | None = None) -> bytes:
        self.download_calls.append((file_id, max_bytes))
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if file_id not in self.files:
            raise Rejected("song_drive_not_found")
        data = self.files[file_id]
        if max_bytes is not None and len(data) > max_bytes:
            raise Rejected("song_drive_response_too_large")
        return data


# ---------------------------------------------------------------------------
# 1. Pure validators & segment parser/matcher (song_schemas.py)
# ---------------------------------------------------------------------------


def test_normalize_song_sections_validates_sorts_sanitizes_and_bounds():
    assert normalize_song_sections("not-a-list") == []
    assert normalize_song_sections(None) == []
    assert (
        normalize_song_sections(
            [{"name": "ok", "start_sec": 0, "end_sec": 10}],
            max_duration_sec=False,
        )
        == []
    )

    long_name = "这是一段超级长的歌曲段落名称超过二十四个字符会被安全截断"
    raw = [
        {"name": "副歌1", "start_sec": 73, "end_sec": 123.5},
        {"name": "  主歌1\n\t ", "start_sec": 4.0, "end_sec": 44.0},
        {"name": long_name, "start_sec": 130.0, "end_sec": 160.0},
        # Invalid entries that must be dropped:
        "not-a-dict",
        {"name": "   ", "start_sec": 0, "end_sec": 10},
        {"name": 123, "start_sec": 0, "end_sec": 10},
        {"name": "布尔起点", "start_sec": True, "end_sec": 20},
        {"name": "布尔终点", "start_sec": 0, "end_sec": True},
        {"name": "无限", "start_sec": float("inf"), "end_sec": 20},
        {"name": "NaN", "start_sec": 0, "end_sec": float("nan")},
        {"name": "负数", "start_sec": -1, "end_sec": 10},
        {"name": "倒置", "start_sec": 50, "end_sec": 20},
        {"name": "太短", "start_sec": 10.0, "end_sec": 12.9},
        {"name": "越界", "start_sec": 180.0, "end_sec": 210.0},
        {"name": "刚好3秒", "start_sec": 50.0, "end_sec": 53.0},
    ]
    out = normalize_song_sections(raw, max_duration_sec=200.0)
    assert [s["name"] for s in out] == [
        "主歌1",
        "刚好3秒",
        "副歌1",
        long_name[:MAX_SECTION_NAME_CHARS],
    ]
    assert out[0] == {"name": "主歌1", "start_sec": 4.0, "end_sec": 44.0}
    assert out[1] == {"name": "刚好3秒", "start_sec": 50.0, "end_sec": 53.0}
    assert out[2] == {"name": "副歌1", "start_sec": 73.0, "end_sec": 123.5}
    assert len(out[3]["name"]) <= MAX_SECTION_NAME_CHARS

    # Bounded to MAX_SONG_SECTIONS (16) in chronological order
    many = [
        {"name": f"段{i}", "start_sec": float(i * 10), "end_sec": float(i * 10 + 5)}
        for i in reversed(range(24))
    ]
    bounded = normalize_song_sections(many)
    assert len(bounded) == MAX_SONG_SECTIONS
    assert bounded[0]["name"] == "段0"
    assert bounded[-1]["name"] == f"段{MAX_SONG_SECTIONS - 1}"


def test_parse_sing_segment_all_kinds_and_rejects_nonsense():
    for raw in (None, "", "   ", "chorus", "CHORUS", "高潮", "默认"):
        assert parse_sing_segment(raw) == {"kind": "chorus"}

    for raw in ("full", "FULL", "完整", "完整版", "全曲"):
        assert parse_sing_segment(raw) == {"kind": "full"}

    for raw in ("73-123", "1:13-2:03", "01:13 - 02:03", "1:13~2:03", "1:13到2:03", "73s-123s"):
        res = parse_sing_segment(raw)
        assert res["kind"] == "range"
        assert res["start_sec"] == 73.0
        assert res["end_sec"] == 123.0
        assert res["label"] == "1:13-2:03"

    for raw in ("1:13", "73s", "73"):
        res = parse_sing_segment(raw)
        assert res["kind"] == "range"
        assert res["start_sec"] == 73.0
        assert res["end_sec"] is None
        assert "1:13" in res["label"]

    assert parse_sing_segment("0:00")["kind"] == "range"
    assert parse_sing_segment("0:00")["start_sec"] == 0.0

    # Negative and nonsense must NOT parse as range or bogus section
    for bad in (
        "-5",
        "-10-20",
        "10--20",
        "2:03-1:13",
        "73-74",
        "1:75",
        "1:60",
        "9999",
        "9999s",
        "20:00",
        "1:13-abc",
        "???",
        "---",
    ):
        assert parse_sing_segment(bad) == {"kind": "chorus"}, f"failed for {bad!r}"

    for sec_name in (
        "主歌1",
        "主歌",
        "副歌1",
        "副歌",
        "桥段",
        "尾声",
        "开头",
        "verse1",
        "chorus1",
        "intro",
        "outro",
        "bridge",
        "pre-chorus",
    ):
        res = parse_sing_segment(sec_name)
        assert res == {"kind": "section", "query": sec_name}


def test_match_song_section_exact_aliases_and_fallbacks():
    sections = [
        {"name": "主歌1", "start_sec": 4.0, "end_sec": 44.0},
        {"name": "预副歌1", "start_sec": 44.0, "end_sec": 70.0},
        {"name": "副歌1", "start_sec": 73.0, "end_sec": 123.0},
        {"name": "主歌2", "start_sec": 125.0, "end_sec": 160.0},
        {"name": "副歌2", "start_sec": 160.0, "end_sec": 200.0},
        {"name": "桥段", "start_sec": 200.0, "end_sec": 225.0},
        {"name": "尾声1", "start_sec": 225.0, "end_sec": 240.0},
        {"name": "尾声2", "start_sec": 240.0, "end_sec": 260.0},
    ]
    assert match_song_section(sections, "主歌1")["name"] == "主歌1"
    assert match_song_section(sections, "主歌")["name"] == "主歌1"
    assert match_song_section(sections, "verse")["name"] == "主歌1"
    assert match_song_section(sections, "verse2")["name"] == "主歌2"
    assert match_song_section(sections, "VERSE 1")["name"] == "主歌1"
    assert match_song_section(sections, "预副歌")["name"] == "预副歌1"
    assert match_song_section(sections, "pre-chorus")["name"] == "预副歌1"
    assert match_song_section(sections, "副歌")["name"] == "副歌1"
    assert match_song_section(sections, "chorus")["name"] == "副歌1"
    assert match_song_section(sections, "chorus2")["name"] == "副歌2"
    assert match_song_section(sections, "桥段")["name"] == "桥段"
    assert match_song_section(sections, "bridge")["name"] == "桥段"
    # Outro matches the LAST outro section
    assert match_song_section(sections, "尾声")["name"] == "尾声2"
    assert match_song_section(sections, "outro")["name"] == "尾声2"
    # Intro/开头 falls back to first section when no dedicated 前奏 section exists
    assert match_song_section(sections, "开头")["name"] == "主歌1"
    assert match_song_section(sections, "intro")["name"] == "主歌1"
    # Unmatched
    assert match_song_section(sections, "主歌9") is None
    assert match_song_section(sections, "不存在") is None
    assert match_song_section([], "主歌") is None


# ---------------------------------------------------------------------------
# 2. Schema auto-migration (songs.py)
# ---------------------------------------------------------------------------


async def test_song_library_migrates_old_db_adding_sections_and_full_duration(store, settings):
    await store.db.executescript(
        """
        DROP TABLE IF EXISTS song_library;
        CREATE TABLE song_library (
          id TEXT PRIMARY KEY,
          title TEXT UNIQUE NOT NULL,
          artist TEXT NOT NULL DEFAULT '',
          tags TEXT NOT NULL DEFAULT '',
          filename TEXT UNIQUE NOT NULL,
          mime_type TEXT NOT NULL,
          digest TEXT UNIQUE NOT NULL,
          byte_size INTEGER NOT NULL,
          duration_ms INTEGER NOT NULL,
          created REAL NOT NULL,
          drive_chorus_id TEXT NOT NULL DEFAULT '',
          drive_full_id TEXT NOT NULL DEFAULT '',
          source_origin TEXT NOT NULL DEFAULT 'local',
          last_used_at REAL NOT NULL DEFAULT 0,
          active_engine TEXT NOT NULL DEFAULT '',
          active_take TEXT NOT NULL DEFAULT '',
          takes_json TEXT NOT NULL DEFAULT '[]',
          audition_status TEXT NOT NULL DEFAULT 'none',
          review_note TEXT NOT NULL DEFAULT '',
          audition_meta_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )
    songs_dir = settings.data_dir / "songs"
    songs_dir.mkdir(parents=True, exist_ok=True)
    sid = uuid.uuid4().hex
    raw = _make_stub_mp3(b"legacy-song")
    (songs_dir / f"{sid}.mp3").write_bytes(raw)
    async with store.transaction():
        await store.db.execute(
            "INSERT INTO song_library("
            "id,title,artist,tags,filename,mime_type,digest,byte_size,duration_ms,created,"
            "drive_chorus_id,drive_full_id,source_origin"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sid,
                "旧库兼容歌",
                "测试歌手",
                "怀旧",
                f"{sid}.mp3",
                "audio/mpeg",
                hashlib.sha256(raw).hexdigest(),
                len(raw),
                12000,
                time.time(),
                "drv-chorus-old",
                "drv-full-old",
                "colab",
            ),
        )

    lib = SongLibrary(store)
    await lib.initialize()
    cols = {r["name"] for r in await store.all("PRAGMA table_info(song_library)")}
    assert {"sections_json", "full_duration_ms"} <= cols

    listed = await lib.list()
    assert len(listed) == 1
    assert listed[0]["sections"] == []
    assert listed[0]["full_duration_ms"] == 0
    assert listed[0]["full_backed"] is True

    # Idempotent re-initialize
    lib2 = SongLibrary(store)
    await lib2.initialize()
    assert lib2.titles == ("旧库兼容歌",)


# ---------------------------------------------------------------------------
# 3. Media probing & slicing (song_media.py)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_REAL_FFMPEG, reason="real ffmpeg/ffprobe not installed")
async def test_probe_audio_duration_ms_and_slice_song_clip_real_ffmpeg(real_mp3_samples):
    full_65s = real_mp3_samples["full_65s"]
    dur_ms = await probe_audio_duration_ms(full_65s, ext_hint="mp3")
    assert 64_000 <= dur_ms <= 66_000

    # Normal slice (10s..22s -> 12s)
    clip, clip_ms = await slice_song_clip(full_65s, start_sec=10.0, duration_sec=12.0)
    assert clip.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))
    assert 11_400 <= clip_ms <= 12_600

    # Slice near end clamps cleanly to remaining track length
    tail_clip, tail_ms = await slice_song_clip(full_65s, start_sec=57.0, duration_sec=20.0)
    assert tail_clip.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))
    assert 7_000 <= tail_ms <= 8_800

    # Extended max_duration_sec up to 180s works for full-capable platforms
    long_clip, long_ms = await slice_song_clip(
        full_65s, start_sec=0.0, duration_sec=60.0, max_duration_sec=180.0
    )
    assert long_clip.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))
    assert 59_000 <= long_ms <= 61_000

    # Invalid ranges rejected with Rejected("invalid_song_clip")
    for kwargs in (
        {"start_sec": -1.0, "duration_sec": 10.0},
        {"start_sec": True, "duration_sec": 10.0},
        {"start_sec": 0.0, "duration_sec": False},
        {"start_sec": float("nan"), "duration_sec": 10.0},
        {"start_sec": 0.0, "duration_sec": 2.0},
        {"start_sec": 0.0, "duration_sec": 58.0, "max_duration_sec": 56.0},
        {"start_sec": 0.0, "duration_sec": 10.0, "max_duration_sec": 200.0},
        {"start_sec": 70.0, "duration_sec": 10.0},
    ):
        with pytest.raises(Rejected, match="invalid_song_clip"):
            await slice_song_clip(full_65s, **kwargs)

    with pytest.raises(Rejected, match="invalid_song_clip"):
        await slice_song_clip(b"NOT_AN_MP3", start_sec=0.0, duration_sec=10.0)


async def test_song_media_passes_protocol_whitelist_file(monkeypatch):
    captured_cmds: list[list[str]] = []

    async def _fake_run_subprocess(
        cmd: list[str], *, timeout_sec: float, error_code: str
    ) -> tuple[bytes, bytes]:
        captured_cmds.append(list(cmd))
        if cmd[0] == "ffprobe":
            return b"30.0\n", b""
        await asyncio.to_thread(Path(cmd[-1]).write_bytes, _make_stub_mp3(b"SLICED"))
        return b"", b""

    from hakimi import song_media

    monkeypatch.setattr(song_media, "_run_subprocess", _fake_run_subprocess)
    dur = await probe_audio_duration_ms(_make_stub_mp3(b"PROBE"), ext_hint="mp3")
    assert dur == 30_000
    assert captured_cmds[0][-3:-1] == ["-protocol_whitelist", "file"]

    captured_cmds.clear()
    clip, clip_ms = await slice_song_clip(_make_stub_mp3(b"FULL"), start_sec=5.0, duration_sec=10.0)
    assert clip.startswith(b"ID3") and clip_ms == 30_000
    assert len(captured_cmds) == 3
    # Input probe, ffmpeg slice, output probe all restrict protocol_whitelist=file
    assert captured_cmds[0][-3:-1] == ["-protocol_whitelist", "file"]
    ff_cmd = captured_cmds[1]
    i_idx = ff_cmd.index("-i")
    assert ff_cmd[i_idx - 2 : i_idx] == ["-protocol_whitelist", "file"]
    assert captured_cmds[2][-3:-1] == ["-protocol_whitelist", "file"]


# ---------------------------------------------------------------------------
# 4. SongLibrary full_cache, singleflight, LRU isolation, sections & takes
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_REAL_FFMPEG, reason="real ffmpeg/ffprobe not installed")
async def test_load_full_audio_singleflight_probing_takes_and_sections(store, real_mp3_samples):
    chorus_a = real_mp3_samples["chorus_10s"]
    chorus_b = _make_stub_mp3(b"TAKE_B_CHORUS")
    full_a = real_mp3_samples["full_65s"]
    full_b = real_mp3_samples["full_25s"]

    drive = _StubDrive(
        {
            "drv-ch-a": chorus_a,
            "drv-ch-b": chorus_b,
            "drv-full-a": full_a,
            "drv-full-b": full_b,
            "drv-bad-magic": b"NOT_MP3_BYTES_AT_ALL",
            "drv-too-big": _make_stub_mp3(b"Z", size=MAX_FULL_SONG_BYTES + 16),
        },
        delay_sec=0.05,
    )
    lib = SongLibrary(store, drive=drive)
    await lib.initialize()

    entry = await lib.register_colab_cover(
        title="星光雨",
        artist="测试乐队",
        tags="治愈",
        digest=hashlib.sha256(chorus_a).hexdigest(),
        byte_size=len(chorus_a),
        duration_ms=10_000,
        drive_chorus_id="drv-ch-a",
        drive_full_id="drv-full-entry-fallback",
        chorus_bytes=chorus_a,
        active_engine="yingmusic_svc",
        active_take="yingmusic_svc",
        takes=[
            {
                "key": "yingmusic_svc",
                "engine": "yingmusic_svc",
                "status": "succeeded",
                "digest": hashlib.sha256(chorus_a).hexdigest(),
                "byte_size": len(chorus_a),
                "duration_ms": 10_000,
                "drive_chorus_id": "drv-ch-a",
                "drive_full_id": "drv-full-a",
            },
            {
                "key": "seed_vc",
                "engine": "seed_vc",
                "status": "succeeded",
                "digest": hashlib.sha256(chorus_b).hexdigest(),
                "byte_size": len(chorus_b),
                "duration_ms": 11_000,
                "drive_chorus_id": "drv-ch-b",
                "drive_full_id": "drv-full-b",
            },
        ],
    )
    song_id = entry["id"]
    assert entry["full_backed"] is True
    assert entry["full_duration_ms"] == 0
    assert entry["sections"] == []

    # Concurrent load_full_audio triggers only ONE Drive download (singleflight)
    # and prefers active take's drive_full_id ("drv-full-a") over entry fallback.
    results = await asyncio.gather(
        lib.load_full_audio(song_id),
        lib.load_full_audio(song_id),
        lib.load_full_audio(song_id),
    )
    assert len(drive.download_calls) == 1
    assert drive.download_calls[0] == ("drv-full-a", MAX_FULL_SONG_BYTES)
    for raw_got, meta_got in results:
        assert raw_got == full_a
        assert 64_000 <= meta_got["full_duration_ms"] <= 66_000

    # Subsequent call hits full_cache/ with zero extra Drive downloads
    raw_cached, meta_cached = await lib.load_full_audio(song_id)
    assert raw_cached == full_a
    assert len(drive.download_calls) == 1
    assert 64_000 <= meta_cached["full_duration_ms"] <= 66_000

    # Persist sections and check public dict + compact catalog_entries()
    updated = await lib.update_sections(
        song_id,
        [
            {"name": "副歌1", "start_sec": 30.0, "end_sec": 55.0},
            {"name": "主歌1", "start_sec": 4.0, "end_sec": 28.0},
        ],
    )
    assert [s["name"] for s in updated["sections"]] == ["主歌1", "副歌1"]

    # Non-empty sections where all items fail bounds must reject (not silently wipe)
    with pytest.raises(Rejected, match="invalid_song_sections"):
        await lib.update_sections(
            song_id,
            [{"name": "越界段", "start_sec": 80.0, "end_sec": 120.0}],
        )
    still_there = await lib.get_entry_by_title("星光雨")
    assert still_there is not None
    assert [s["name"] for s in still_there["sections"]] == ["主歌1", "副歌1"]
    catalog = lib.catalog_entries()
    assert len(catalog) == 1
    assert catalog[0]["title"] == "星光雨"
    assert catalog[0]["full_available"] is True
    assert 64 <= catalog[0]["full_duration_sec"] <= 66
    assert catalog[0]["sections"] == ["主歌1 0:04-0:28", "副歌1 0:30-0:55"]

    # Switching take preserves sections and loads the new take's full audio!
    switched = await lib.switch_take(song_id, "seed_vc")
    assert switched["active_take"] == "seed_vc"
    assert [s["name"] for s in switched["sections"]] == ["主歌1", "副歌1"]

    raw_b, _ = await lib.load_full_audio(song_id)
    assert raw_b == full_b
    assert drive.download_calls[-1] == ("drv-full-b", MAX_FULL_SONG_BYTES)

    # Reload fresh SongLibrary from SQLite to confirm persistence of sections + full_duration_ms
    lib_reloaded = SongLibrary(store, drive=drive)
    await lib_reloaded.initialize()
    reloaded_entry = await lib_reloaded.get_entry_by_title("星光雨")
    assert reloaded_entry is not None
    assert [s["name"] for s in reloaded_entry["sections"]] == ["主歌1", "副歌1"]
    assert 64_000 <= reloaded_entry["full_duration_ms"] <= 66_000

    # Song without drive_full_id raises song_full_unavailable
    no_full_mp3 = _make_stub_mp3(b"NO_FULL_CHORUS")
    no_full = await lib.register_colab_cover(
        title="仅高潮曲",
        digest=hashlib.sha256(no_full_mp3).hexdigest(),
        byte_size=len(no_full_mp3),
        duration_ms=15_000,
        drive_chorus_id="drv-ch-a",
        drive_full_id="",
        chorus_bytes=no_full_mp3,
    )
    with pytest.raises(Rejected, match="song_full_unavailable"):
        await lib.load_full_audio(no_full["id"])

    # Invalid magic / oversized full file raises song_full_unavailable
    bad_ch = _make_stub_mp3(b"BAD_FULL_CHORUS")
    bad_entry = await lib.register_colab_cover(
        title="坏完整版",
        digest=hashlib.sha256(bad_ch).hexdigest(),
        byte_size=len(bad_ch),
        duration_ms=15_000,
        drive_chorus_id="drv-ch-a",
        drive_full_id="drv-bad-magic",
        chorus_bytes=bad_ch,
    )
    with pytest.raises(Rejected, match="song_full_unavailable"):
        await lib.load_full_audio(bad_entry["id"])

    big_ch = _make_stub_mp3(b"BIG_FULL_CHORUS")
    big_entry = await lib.register_colab_cover(
        title="超大完整版",
        digest=hashlib.sha256(big_ch).hexdigest(),
        byte_size=len(big_ch),
        duration_ms=15_000,
        drive_chorus_id="drv-ch-a",
        drive_full_id="drv-too-big",
        chorus_bytes=big_ch,
    )
    with pytest.raises(Rejected, match="song_full_unavailable"):
        await lib.load_full_audio(big_entry["id"])


async def test_full_cache_lru_eviction_never_touches_chorus_or_local(store, settings):
    # Cap full_cache at 2500 bytes so 2 x 1000B fit, 3rd evicts LRU
    custom_settings = SimpleNamespace(
        data_dir=settings.data_dir,
        song_cache_max_bytes=10 * 1024 * 1024,
        song_full_cache_max_bytes=2500,
    )
    full_1 = _make_stub_mp3(b"F1", size=1000)
    full_2 = _make_stub_mp3(b"F2", size=1000)
    full_3 = _make_stub_mp3(b"F3", size=1000)
    ch_1 = _make_stub_mp3(b"C1", size=300)
    ch_2 = _make_stub_mp3(b"C2", size=300)
    ch_3 = _make_stub_mp3(b"C3", size=300)
    local_raw = _make_stub_mp3(b"LOCAL", size=400)

    drive = _StubDrive({"f1": full_1, "f2": full_2, "f3": full_3})
    lib = SongLibrary(store, drive=drive, settings=custom_settings)
    await lib.initialize()

    # Add a pure local song directly into songs/ + SQLite
    local_id = uuid.uuid4().hex
    local_path = lib.root / f"{local_id}.mp3"
    local_path.write_bytes(local_raw)
    async with store.transaction():
        await store.db.execute(
            "INSERT INTO song_library("
            "id,title,artist,tags,filename,mime_type,digest,byte_size,duration_ms,created,"
            "drive_chorus_id,drive_full_id,source_origin"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                local_id,
                "纯本地曲",
                "",
                "",
                f"{local_id}.mp3",
                "audio/mpeg",
                hashlib.sha256(local_raw).hexdigest(),
                len(local_raw),
                10_000,
                time.time(),
                "",
                "",
                "local",
            ),
        )
    lib.initialized = False
    await lib.initialize()

    e1 = await lib.register_colab_cover(
        title="歌一",
        digest=hashlib.sha256(ch_1).hexdigest(),
        byte_size=len(ch_1),
        duration_ms=10_000,
        drive_chorus_id="c1",
        drive_full_id="f1",
        chorus_bytes=ch_1,
    )
    e2 = await lib.register_colab_cover(
        title="歌二",
        digest=hashlib.sha256(ch_2).hexdigest(),
        byte_size=len(ch_2),
        duration_ms=10_000,
        drive_chorus_id="c2",
        drive_full_id="f2",
        chorus_bytes=ch_2,
    )
    e3 = await lib.register_colab_cover(
        title="歌三",
        digest=hashlib.sha256(ch_3).hexdigest(),
        byte_size=len(ch_3),
        duration_ms=10_000,
        drive_chorus_id="c3",
        drive_full_id="f3",
        chorus_bytes=ch_3,
    )

    # Load 1, load 2, touch 1 again -> 2 is LRU
    await lib.load_full_audio(e1["id"])
    await lib.load_full_audio(e2["id"])
    await lib.load_full_audio(e1["id"])
    # Load 3 -> exceeds 2500B cap -> evicts 2, keeps 1 & 3
    await lib.load_full_audio(e3["id"])

    cached_files = {p.name for p in lib.full_cache_root.glob("*.mp3")}
    assert len(cached_files) == 2
    assert any(name.startswith(f"{e1['id']}_") for name in cached_files)
    assert any(name.startswith(f"{e3['id']}_") for name in cached_files)
    assert not any(name.startswith(f"{e2['id']}_") for name in cached_files)

    # Local song & all chorus cache files in self.root are untouched!
    assert local_path.is_file()
    for e in (e1, e2, e3):
        assert (lib.root / f"{e['id']}.mp3").is_file()


# ---------------------------------------------------------------------------
# 5. SongLibrary.load_for_delivery (chorus / full / section / range / fallback)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_REAL_FFMPEG, reason="real ffmpeg/ffprobe not installed")
async def test_load_for_delivery_chorus_full_section_range_and_fallbacks(store, real_mp3_samples):
    chorus_10s = real_mp3_samples["chorus_10s"]
    full_65s = real_mp3_samples["full_65s"]
    chorus_no_full = _make_stub_mp3(b"ONLY_CHORUS_BYTES")

    drive = _StubDrive({"drv-ch": chorus_10s, "drv-full": full_65s})
    lib = SongLibrary(store, drive=drive)
    await lib.initialize()

    entry = await lib.register_colab_cover(
        title="云海之上",
        digest=hashlib.sha256(chorus_10s).hexdigest(),
        byte_size=len(chorus_10s),
        duration_ms=10_000,
        drive_chorus_id="drv-ch",
        drive_full_id="drv-full",
        chorus_bytes=chorus_10s,
    )
    await lib.update_sections(
        entry["id"],
        [
            {"name": "主歌1", "start_sec": 2.0, "end_sec": 14.0},
            {"name": "副歌1", "start_sec": 20.0, "end_sec": 35.0},
            {"name": "桥段", "start_sec": 40.0, "end_sec": 52.0},
        ],
        full_duration_ms=65_000,
    )

    await lib.register_colab_cover(
        title="无完整版曲",
        digest=hashlib.sha256(chorus_no_full).hexdigest(),
        byte_size=len(chorus_no_full),
        duration_ms=10_000,
        drive_chorus_id="drv-ch-only",
        drive_full_id="",
        chorus_bytes=chorus_no_full,
    )

    # 1) Default chorus delivery
    raw, fmt, mime, dur, title = await lib.load_for_delivery("云海之上")
    assert raw == chorus_10s and fmt == "mp3" and mime == "audio/mpeg"
    assert dur == 10_000 and title == "云海之上"

    # 2) Full song with allow_full=True returns raw MP3 even when preferred_fmt="ogg_opus"
    raw_f, fmt_f, mime_f, dur_f, title_f = await lib.load_for_delivery(
        "云海之上", preferred_fmt="ogg_opus", segment="完整版", allow_full=True
    )
    assert raw_f == full_65s
    assert fmt_f == "mp3" and mime_f == "audio/mpeg"
    assert 64_000 <= dur_f <= 66_000
    assert title_f == "云海之上（完整版）"

    # 3) Full song with allow_full=False (QQ) falls back to chorus
    raw_qq, fmt_qq, _, dur_qq, title_qq = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="full", allow_full=False
    )
    assert raw_qq == chorus_10s and fmt_qq == "mp3" and dur_qq == 10_000 and title_qq == "云海之上"

    # 4) Full song on track without drive_full_id falls back to chorus
    raw_nf, _, _, _, title_nf = await lib.load_for_delivery(
        "无完整版曲", segment="full", allow_full=True
    )
    assert raw_nf == chorus_no_full and title_nf == "无完整版曲"

    # 5) Named section match (both MP3 and OGG Opus)
    sec_mp3, fmt_s, mime_s, dur_s, title_s = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="verse1", allow_full=False
    )
    assert fmt_s == "mp3" and mime_s == "audio/mpeg"
    assert 11_400 <= dur_s <= 12_600
    assert title_s == "云海之上（主歌1）"
    assert sec_mp3 != chorus_10s

    sec_ogg, fmt_so, mime_so, dur_so, title_so = await lib.load_for_delivery(
        "云海之上", preferred_fmt="ogg_opus", segment="桥段", allow_full=False
    )
    assert fmt_so == "ogg_opus" and mime_so == "audio/ogg"
    assert sec_ogg.startswith(b"OggS")
    assert 11_400 <= dur_so <= 12_600
    assert title_so == "云海之上（桥段）"

    # 6) Unmatched outro fallback (last 50s -> 15..65s) when no 尾声 section exists
    outro_raw, _, _, dur_out, title_out = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="尾声", allow_full=False
    )
    assert 49_000 <= dur_out <= 51_000
    assert title_out == "云海之上（尾声）"
    assert outro_raw.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))

    # 7) Clear sections -> unmatched 开头 slices 0..50s; unmatched random falls back to chorus
    await lib.update_sections(entry["id"], [])
    intro_raw, _, _, dur_in, title_in = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="开头", allow_full=False
    )
    assert 49_000 <= dur_in <= 51_000
    assert title_in == "云海之上（开头）"
    assert intro_raw.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))

    fb_raw, _, _, dur_fb, title_fb = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="随机不存在段落", allow_full=False
    )
    assert fb_raw == chorus_10s and dur_fb == 10_000 and title_fb == "云海之上"

    # 8) Range slicing: QQ clamps to 56s; Telegram allows >56s up to 180s
    rng_qq, _, _, dur_rqq, title_rqq = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="0:00-1:03", allow_full=False
    )
    assert 55_000 <= dur_rqq <= 57_000
    assert title_rqq == "云海之上（0:00-0:56）"
    assert rng_qq.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))

    rng_tg, _, _, dur_rtg, title_rtg = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="0:00-1:03", allow_full=True
    )
    assert 62_000 <= dur_rtg <= 64_000
    assert title_rtg == "云海之上（0:00-1:03）"
    assert rng_tg.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))

    # 9) Start-only range near end clamps to remaining track length
    rng_tail, _, _, dur_rtail, title_rtail = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="0:55", allow_full=False
    )
    assert 9_000 <= dur_rtail <= 11_000
    assert title_rtail == "云海之上（0:55起）"
    assert rng_tail.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3"))

    # 10) Out-of-bounds range falls back gracefully to chorus
    oob_raw, _, _, dur_oob, title_oob = await lib.load_for_delivery(
        "云海之上", preferred_fmt="mp3", segment="3:00", allow_full=True
    )
    assert oob_raw == chorus_10s and dur_oob == 10_000 and title_oob == "云海之上"


# ---------------------------------------------------------------------------
# 6. Admin API routes (song_admin.py)
# ---------------------------------------------------------------------------


async def test_song_admin_sections_analyze_and_full_audio_routes(settings):
    s = settings.model_copy(update={"admin_token": SecretStr(ADMIN_TOKEN)})
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    chorus_mp3 = _make_stub_mp3(b"ADMIN_CHORUS")
    full_mp3 = _make_stub_mp3(b"ADMIN_FULL", size=2048)

    async with app.router.lifespan_context(app):
        svc = app.state.service
        svc.songs.drive = _StubDrive({"drv-ch": chorus_mp3, "drv-full": full_mp3})
        entry = await svc.songs.register_colab_cover(
            title="后台测试歌",
            digest=hashlib.sha256(chorus_mp3).hexdigest(),
            byte_size=len(chorus_mp3),
            duration_ms=12_000,
            drive_chorus_id="drv-ch",
            drive_full_id="drv-full",
            chorus_bytes=chorus_mp3,
        )
        song_id = entry["id"]

        no_full_mp3 = _make_stub_mp3(b"ADMIN_NO_FULL")
        no_full = await svc.songs.register_colab_cover(
            title="后台无完整版",
            digest=hashlib.sha256(no_full_mp3).hexdigest(),
            byte_size=len(no_full_mp3),
            duration_ms=12_000,
            drive_chorus_id="drv-ch-nf",
            drive_full_id="",
            chorus_bytes=no_full_mp3,
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
        ) as client:
            # 1) PUT /sections updates & returns sorted sections
            r_put = await client.put(
                f"/admin/api/songs/{song_id}/sections",
                headers=headers,
                json={
                    "sections": [
                        {"name": "副歌1", "start_sec": 73, "end_sec": 123},
                        {"name": "主歌1", "start_sec": 4, "end_sec": 44},
                    ]
                },
            )
            assert r_put.status_code == 200
            body_put = r_put.json()
            assert [sec["name"] for sec in body_put["sections"]] == ["主歌1", "副歌1"]
            assert body_put["full_backed"] is True

            # Invalid payloads rejected with 400
            for bad_payload in (
                {"sections": [{"name": "短", "start_sec": 0, "end_sec": 2}]},
                {"sections": [{"name": "布尔", "start_sec": True, "end_sec": 20}]},
                {"sections": [{"name": "   ", "start_sec": 0, "end_sec": 20}]},
                {"sections": [{"name": "ok", "start_sec": 0, "end_sec": 10, "extra": 1}]},
                {"sections": "not-a-list"},
            ):
                r_bad = await client.put(
                    f"/admin/api/songs/{song_id}/sections",
                    headers=headers,
                    json=bad_payload,
                )
                assert r_bad.status_code == 400, f"expected 400 for {bad_payload!r}"

            r_404 = await client.put(
                f"/admin/api/songs/{'a' * 32}/sections",
                headers=headers,
                json={"sections": []},
            )
            assert r_404.status_code == 404

            # 2) GET /audio (default chorus) + GET /audio/full + X-Song-Mode header
            r_ch = await client.get(f"/admin/api/songs/{song_id}/audio", headers=headers)
            assert r_ch.status_code == 200
            assert r_ch.content == chorus_mp3

            r_full = await client.get(f"/admin/api/songs/{song_id}/audio/full", headers=headers)
            assert r_full.status_code == 200
            assert r_full.headers["content-type"].startswith("audio/mpeg")
            assert r_full.content == full_mp3

            r_full_hdr = await client.get(
                f"/admin/api/songs/{song_id}/audio",
                headers={**headers, "X-Song-Mode": "full"},
            )
            assert r_full_hdr.status_code == 200
            assert r_full_hdr.content == full_mp3

            r_nf = await client.get(f"/admin/api/songs/{no_full['id']}/audio/full", headers=headers)
            assert r_nf.status_code == 404

            r_bad_mode = await client.get(
                f"/admin/api/songs/{song_id}/audio",
                headers={**headers, "X-Song-Mode": "bogus"},
            )
            assert r_bad_mode.status_code == 400

            # 3) POST /analyze-sections delegates to song_studio.analyze_song_sections
            studio_mod = svc.modules.systems["song_studio"]
            called_ids: list[str] = []

            async def _fake_analyze(target_id: str) -> dict[str, Any]:
                called_ids.append(target_id)
                return await svc.songs.update_sections(
                    target_id,
                    [{"name": "AI主歌", "start_sec": 5.0, "end_sec": 35.0}],
                    full_duration_ms=180_000,
                )

            orig_analyze = getattr(studio_mod, "analyze_song_sections", None)
            studio_mod.analyze_song_sections = _fake_analyze
            try:
                r_an = await client.post(
                    f"/admin/api/songs/{song_id}/analyze-sections", headers=headers
                )
                assert r_an.status_code == 200
                assert called_ids == [song_id]
                data_an = r_an.json()
                assert data_an["full_duration_ms"] == 180_000
                assert data_an["sections"] == [
                    {"name": "AI主歌", "start_sec": 5.0, "end_sec": 35.0}
                ]

                async def _raise_unavailable(_target_id: str) -> dict[str, Any]:
                    raise Rejected("song_full_unavailable")

                studio_mod.analyze_song_sections = _raise_unavailable
                r_nf_an = await client.post(
                    f"/admin/api/songs/{song_id}/analyze-sections", headers=headers
                )
                assert r_nf_an.status_code == 404

                async def _raise_bad_output(_target_id: str) -> dict[str, Any]:
                    raise Rejected("invalid_sections_output")

                studio_mod.analyze_song_sections = _raise_bad_output
                r_bad_an = await client.post(
                    f"/admin/api/songs/{song_id}/analyze-sections", headers=headers
                )
                assert r_bad_an.status_code == 503

                # Verify all analyze_song_sections error code -> HTTP status mappings
                for err_code, expected_status in (
                    ("sections_gateway_unavailable", 503),
                    ("audio_transcoder_unavailable", 503),
                    ("audio_transcode_timeout", 408),
                    ("audio_too_large", 413),
                    ("audio_duration_invalid", 400),
                ):

                    async def _raise_code(_target_id: str, _c: str = err_code) -> dict[str, Any]:
                        raise Rejected(_c)

                    studio_mod.analyze_song_sections = _raise_code
                    r_err = await client.post(
                        f"/admin/api/songs/{song_id}/analyze-sections", headers=headers
                    )
                    assert r_err.status_code == expected_status, (
                        f"{err_code} expected {expected_status}, got {r_err.status_code}"
                    )

                # PUT /sections exceeding song full_duration_ms returns 400 without wiping sections
                r_oob_sec = await client.put(
                    f"/admin/api/songs/{song_id}/sections",
                    headers=headers,
                    json={"sections": [{"name": "越界段", "start_sec": 200, "end_sec": 240}]},
                )
                assert r_oob_sec.status_code == 400
                cur_entry = await svc.songs.get_entry_by_title("后台测试歌")
                assert cur_entry is not None
                assert cur_entry["sections"] == [
                    {"name": "AI主歌", "start_sec": 5.0, "end_sec": 35.0}
                ]

                # Explicit empty list still clears sections cleanly
                r_clear = await client.put(
                    f"/admin/api/songs/{song_id}/sections",
                    headers=headers,
                    json={"sections": []},
                )
                assert r_clear.status_code == 200
                assert r_clear.json()["sections"] == []

                # Missing song_studio module -> 503
                saved_mod = svc.modules.systems.pop("song_studio")
                try:
                    r_503 = await client.post(
                        f"/admin/api/songs/{song_id}/analyze-sections", headers=headers
                    )
                    assert r_503.status_code == 503
                finally:
                    svc.modules.systems["song_studio"] = saved_mod
            finally:
                if orig_analyze is None:
                    delattr(studio_mod, "analyze_song_sections")
                else:
                    studio_mod.analyze_song_sections = orig_analyze
