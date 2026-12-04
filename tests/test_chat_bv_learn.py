"""Tests for BV / video URL song learning entry points (owner-chat action & /学歌)."""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from hakimi.commands import HELP, handle_learn_song_command
from hakimi.models import FileRef, Message
from hakimi.outbound_actions import ChatActionTrigger
from hakimi.security import Rejected
from hakimi.service import Service, _LearnSongArgs
from hakimi_plugin_sdk import ToolCallResult
from tests.fakes import FakeBili, FakeGateway, FakeSender

BV_SUNSET = "BV1oG4y1U77G"
BV_OTHER = "BV1xx411c7mD"
YT_ID = "dQw4w9WgXcQ"


def _colab_settings(settings):
    return settings.model_copy(
        update={
            "colab_worker_url": "http://127.0.0.1:12146",
            "colab_worker_token": SecretStr("test-colab-worker-token-never-live"),
            "owner_qq_id": "20000",
        }
    )


def _owner_dm(
    text: str,
    *,
    user_id: str = "20000",
    kind: str = "private",
    conversation_id: str | None = None,
    **extra: Any,
) -> Message:
    return Message(
        platform="onebot",
        bot_id="10000",
        event_id=f"ev-{time.time_ns()}",
        user_id=user_id,
        kind=kind,
        conversation_id=conversation_id or (user_id if kind == "private" else "40000"),
        text=text,
        addressed=True,
        created_at=time.time(),
        **extra,
    )


class _SpySongs:
    def __init__(self, *, reject_with: str | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reject_with = reject_with

    async def request_learn_song(self, title: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((title, dict(kwargs)))
        if self.reject_with is not None:
            raise Rejected(self.reject_with)
        return {"id": "job-bv-test-001", "engine": kwargs.get("engine", "dual")}


class _FakeSongFinderBus:
    def __init__(self) -> None:
        self.invocations: list[tuple[str, str, dict[str, Any]]] = []

    def has_tool(self, plugin_id: str, action_name: str, *, require_enabled: bool = True) -> bool:
        del require_enabled
        return plugin_id == "song_finder" and action_name == "song_finder.fetch_source"

    async def invoke_tool(
        self, plugin_id: str, action_name: str, args: dict[str, Any], **_kwargs: Any
    ) -> ToolCallResult:
        self.invocations.append((plugin_id, action_name, dict(args)))
        raw = b"FAKE_BV_SOURCE_M4A_BYTES"
        return ToolCallResult(
            data={
                "provider": "bilibili_public",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "filename": f"{args.get('title') or 'track'}.m4a",
            },
            blob=raw,
            blob_mime_type="audio/mp4",
            blob_filename=f"{args.get('title') or 'track'}.m4a",
        )


def test_learn_song_args_and_help_expose_bv_source_support() -> None:
    parsed = _LearnSongArgs.model_validate({"title": "日落大道", "source_bvid": BV_SUNSET})
    assert parsed.source_bvid == BV_SUNSET

    defaulted = _LearnSongArgs.model_validate({"title": "日落大道"})
    assert defaulted.source_bvid == ""

    schema = _LearnSongArgs.model_json_schema()
    assert "source_bvid" in schema["properties"]
    assert "source_bvid" not in schema.get("required", [])
    assert schema["properties"]["source_bvid"]["maxLength"] == 240
    assert "BV" in schema["properties"]["source_bvid"]["description"]

    with pytest.raises(ValidationError):
        _LearnSongArgs.model_validate({"title": "日落大道", "source_bvid": "x" * 241})
    with pytest.raises(ValidationError):
        _LearnSongArgs.model_validate({"title": "日落大道", "source_bvid": 12345})

    assert "BV" in HELP


async def test_owner_chat_action_schema_explicit_source_fallback_and_notices(
    settings, store, monkeypatch
) -> None:
    s = _colab_settings(settings)
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        await svc.world_state.initialize()
        await svc.life_engine.initialize()
        await svc.songs.initialize()

        collected = svc._collect_owner_chat_actions()
        learn_spec = next(a for a in collected if a["action_name"] == "song_studio.learn_song")
        assert "BV" in learn_spec["description"]
        assert "source_bvid" in learn_spec["description"]
        assert "source_bvid" in learn_spec["arguments"]

        spy = _SpySongs()
        svc.songs = spy  # type: ignore[assignment]
        alerts: list[tuple[str, str]] = []

        async def fake_alert(key: str, text: str) -> None:
            alerts.append((key, text))

        monkeypatch.setattr(svc.proactive, "alert", fake_alert)

        # 1) Explicit source_bvid forwarded as candidate_id
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps(
                    {"title": "日落大道", "artist": "梁博", "source_bvid": BV_SUNSET}
                ),
            ),
            context_message=_owner_dm("帮我学这首"),
        )
        assert spy.calls[-1][0] == "日落大道"
        assert spy.calls[-1][1]["artist"] == "梁博"
        assert spy.calls[-1][1]["candidate_id"] == BV_SUNSET

        # 2) Explicit video URL forwarded verbatim
        yt_url = f"https://youtu.be/{YT_ID}"
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "Never Gonna", "source_bvid": yt_url}),
            ),
            context_message=_owner_dm("学这首"),
        )
        assert spy.calls[-1][1]["candidate_id"] == yt_url

        # 3) Fallback extracts BVID from context_message.text (including adjacent CJK & URL)
        for text in (
            f"帮我学唱日落大道 {BV_SUNSET}",
            f"帮我学唱这首{BV_SUNSET}吧",
            f"用这个视频学 https://www.bilibili.com/video/{BV_SUNSET}/?p=1",
        ):
            await svc._run_owner_chat_action(
                ChatActionTrigger(
                    action_name="song_studio.learn_song",
                    arguments_json=json.dumps({"title": "日落大道"}),
                ),
                context_message=_owner_dm(text),
            )
            assert spy.calls[-1][1]["candidate_id"] == BV_SUNSET

        # 4) Fallback extracts BVID from context_message.video_ids (Bilibili share card)
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "日落大道"}),
            ),
            context_message=_owner_dm("帮我学唱这首歌", video_ids=[BV_SUNSET]),
        )
        assert spy.calls[-1][1]["candidate_id"] == BV_SUNSET

        # 5) Malformed / ASCII-embedded BV tokens are NOT falsely scraped from text
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "晴天"}),
            ),
            context_message=_owner_dm(f"abc{BV_SUNSET} {BV_SUNSET}1 BV1000000000"),
        )
        assert "candidate_id" not in spy.calls[-1][1]

        # 6) Audio attachment takes precedence over text fallback when source_bvid is omitted
        async def fake_read_audio(ref: FileRef, ctx: Message, **_kw: Any):
            del ref, ctx
            return b"ID3\x03\x00\x00\x00\x00\x00\x00AUDIO", "demo.mp3"

        monkeypatch.setattr(svc.files, "read_audio_attachment", fake_read_audio)
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "附件优先"}),
            ),
            context_message=_owner_dm(
                f"附带了音频，顺便提一嘴 {BV_SUNSET}",
                files=[FileRef(name="demo.mp3", file_id="fid-1")],
            ),
        )
        assert spy.calls[-1][1]["audio_bytes"] is not None
        assert "candidate_id" not in spy.calls[-1][1]

        # 7) Error notices for invalid_song_source and source_not_found
        spy.reject_with = "invalid_song_source"
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps(
                    {"title": "坏链接", "source_bvid": "https://evil.test/x"}
                ),
            ),
            context_message=_owner_dm("学一下"),
        )
        assert alerts[-1][0].startswith("song_prep_invalid_song_source_")
        assert "BV" in alerts[-1][1] and "无效" in alerts[-1][1]

        spy.reject_with = "source_not_found"
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "冷门曲"}),
            ),
            context_message=_owner_dm("帮我找这首"),
        )
        first_not_found_key = alerts[-1][0]
        assert first_not_found_key.startswith("song_prep_source_not_found_")
        assert "可以把原曲音频或 B 站 BV 号直接发给我，或传到云盘 inbox/ 再开练喵~" in alerts[-1][1]

        # Back-to-back source_not_found failures for another song (or retry) use unique alert keys
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "枝垂樱", "artist": "Anna"}),
            ),
            context_message=_owner_dm("再学一首枝垂樱"),
        )
        second_not_found_key = alerts[-1][0]
        assert second_not_found_key.startswith("song_prep_source_not_found_")
        assert second_not_found_key != first_not_found_key
        assert "枝垂樱" in alerts[-1][1]

        # 8) Non-owner is strictly blocked even with source_bvid
        before = len(spy.calls)
        spy.reject_with = None
        stranger = _owner_dm(f"学 {BV_SUNSET}", user_id="30000", conversation_id="30000")
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "偷跑", "source_bvid": BV_SUNSET}),
            ),
            context_message=stranger,
        )
        assert len(spy.calls) == before
    finally:
        await svc.stop()


@pytest.mark.parametrize(
    ("raw_args", "expected_title", "expected_artist", "expected_candidate"),
    [
        (f"日落大道 {BV_SUNSET}", "日落大道", "", BV_SUNSET),
        (f"日落大道 梁博 {BV_SUNSET}", "日落大道 梁博", "", BV_SUNSET),
        (f"日落大道 artist=梁博 {BV_SUNSET}", "日落大道", "梁博", BV_SUNSET),
        (f"{BV_SUNSET} 日落大道", "日落大道", "", BV_SUNSET),
        (f"日落大道 （{BV_SUNSET}），", "日落大道", "", BV_SUNSET),
        (
            f"日落大道 https://www.bilibili.com/video/{BV_SUNSET}",
            "日落大道",
            "",
            f"https://www.bilibili.com/video/{BV_SUNSET}",
        ),
        (
            f"日落大道 https://www.bilibili.com/video/{BV_SUNSET}/?p=1&vd_source=abc",
            "日落大道",
            "",
            f"https://www.bilibili.com/video/{BV_SUNSET}/?p=1&vd_source=abc",
        ),
        (
            f"日落大道 www.bilibili.com/video/{BV_SUNSET}",
            "日落大道",
            "",
            f"https://www.bilibili.com/video/{BV_SUNSET}",
        ),
        (
            f"日落大道 https://youtu.be/{YT_ID}",
            "日落大道",
            "",
            f"https://youtu.be/{YT_ID}",
        ),
        (
            f"日落大道 https://www.youtube.com/watch?v={YT_ID}",
            "日落大道",
            "",
            f"https://www.youtube.com/watch?v={YT_ID}",
        ),
        (
            f"日落大道 bilibili_public:{BV_SUNSET}",
            "日落大道",
            "",
            f"bilibili_public:{BV_SUNSET}",
        ),
        (f"日落大道 bv={BV_SUNSET}", "日落大道", "", BV_SUNSET),
        (
            f"日落大道 source=https://www.bilibili.com/video/{BV_SUNSET}?p=1",
            "日落大道",
            "",
            f"https://www.bilibili.com/video/{BV_SUNSET}?p=1",
        ),
        (
            f"日落大道 candidate=bilibili_public:{BV_SUNSET}",
            "日落大道",
            "",
            f"bilibili_public:{BV_SUNSET}",
        ),
        (f"日落大道 --bv {BV_SUNSET}", "日落大道", "", BV_SUNSET),
        (
            f"日落大道 --source https://youtu.be/{YT_ID}",
            "日落大道",
            "",
            f"https://youtu.be/{YT_ID}",
        ),
    ],
)
async def test_slash_learn_song_parses_bv_and_video_sources(
    settings,
    raw_args: str,
    expected_title: str,
    expected_artist: str,
    expected_candidate: str,
) -> None:
    spy = _SpySongs()
    fake_svc = SimpleNamespace(
        s=settings.model_copy(update={"owner_qq_id": "20000"}),
        songs=spy,
    )
    reply = await handle_learn_song_command(fake_svc, _owner_dm(f"/学歌 {raw_args}"), raw_args)
    assert "指定视频音源" in reply
    assert expected_title in reply
    assert len(spy.calls) == 1
    title, kwargs = spy.calls[0]
    assert title == expected_title
    assert kwargs["artist"] == expected_artist
    assert kwargs["candidate_id"] == expected_candidate


async def test_slash_learn_song_errors_usage_and_permissions(settings) -> None:
    spy = _SpySongs()
    fake_svc = SimpleNamespace(
        s=settings.model_copy(update={"owner_qq_id": "20000"}),
        songs=spy,
    )

    # Empty usage mentions BV
    usage = await handle_learn_song_command(fake_svc, _owner_dm("/学歌"), "")
    assert "BV" in usage

    # Missing title when only BV given
    no_title = await handle_learn_song_command(fake_svc, _owner_dm(f"/学歌 {BV_SUNSET}"), BV_SUNSET)
    assert "请提供歌名" in no_title and "BV" in no_title
    assert spy.calls == []

    # Multiple sources rejected cleanly
    dup = await handle_learn_song_command(
        fake_svc,
        _owner_dm(f"/学歌 日落大道 {BV_SUNSET} {BV_OTHER}"),
        f"日落大道 {BV_SUNSET} {BV_OTHER}",
    )
    assert "一次只能指定一个原曲来源" in dup
    assert spy.calls == []

    # Empty flag / missing flag value
    empty_bv = await handle_learn_song_command(
        fake_svc, _owner_dm("/学歌 日落大道 bv="), "日落大道 bv="
    )
    assert "用法" in empty_bv
    dangling = await handle_learn_song_command(
        fake_svc, _owner_dm("/学歌 日落大道 --bv"), "日落大道 --bv"
    )
    assert "用法" in dangling
    assert spy.calls == []

    # invalid_song_source mapped cleanly without echoing untrusted URL
    spy.reject_with = "invalid_song_source"
    bad_url = "https://evil.example/secret-path"
    bad_reply = await handle_learn_song_command(
        fake_svc, _owner_dm(f"/学歌 日落大道 {bad_url}"), f"日落大道 {bad_url}"
    )
    assert "格式无效" in bad_reply and "BV" in bad_reply
    assert "evil.example" not in bad_reply
    assert spy.calls[-1][1]["candidate_id"] == bad_url

    # source_not_found updated to mention BV number
    spy.reject_with = "source_not_found"
    not_found = await handle_learn_song_command(fake_svc, _owner_dm("/学歌 冷门曲"), "冷门曲")
    assert "BV" in not_found and "inbox/" in not_found

    # Non-owner and group rejected before parsing
    spy.reject_with = None
    with pytest.raises(Rejected, match="owner_private_only"):
        await handle_learn_song_command(
            fake_svc,
            _owner_dm(f"/学歌 日落大道 {BV_SUNSET}", user_id="30000", conversation_id="30000"),
            f"日落大道 {BV_SUNSET}",
        )
    with pytest.raises(Rejected, match="owner_private_only"):
        await handle_learn_song_command(
            fake_svc,
            _owner_dm(f"/学歌 日落大道 {BV_SUNSET}", kind="group", conversation_id="40000"),
            f"日落大道 {BV_SUNSET}",
        )


async def test_chat_and_slash_bv_learn_e2e_with_real_song_library(
    settings, store, monkeypatch
) -> None:
    """Verify both /学歌 and owner-chat action flow end-to-end into song_finder & Colab."""
    s = _colab_settings(settings)
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender())
    finder_bus = _FakeSongFinderBus()
    submitted_jobs: list[tuple[str, dict[str, Any], str]] = []
    uploaded_inbox: list[tuple[str, bytes]] = []
    try:
        await svc.world_state.initialize()
        await svc.life_engine.initialize()
        await svc.songs.initialize()
        svc.songs.plugin_bus = finder_bus

        async def fake_upload_inbox(
            filename: str, raw: bytes, *, mime_type: str = "application/octet-stream"
        ) -> dict[str, Any]:
            del mime_type
            uploaded_inbox.append((filename, raw))
            return {
                "file_id": f"inbox-bv-{len(uploaded_inbox)}",
                "name": filename,
                "size": len(raw),
            }

        async def fake_submit_job(
            job_type: str,
            payload: dict[str, Any],
            *,
            requester: str = "owner",
            gpu: str | None = None,
            fallback_gpus: list[str] | tuple[str, ...] | None = None,
        ) -> dict[str, Any]:
            del gpu, fallback_gpus
            submitted_jobs.append((job_type, dict(payload), requester))
            return {
                "id": f"job-bv-{len(submitted_jobs):025d}",
                "job_type": job_type,
                "status": "queued",
                "payload": payload,
                "created_at": time.time(),
            }

        monkeypatch.setattr(svc.songs.drive, "upload_inbox_bytes", fake_upload_inbox)
        monkeypatch.setattr(svc.colab_compute, "submit_job", fake_submit_job)

        # 1) /学歌 with bare BVID + artist
        reply = await svc.command(_owner_dm(f"/学歌 日落大道 artist=梁博 {BV_SUNSET}"))
        assert reply is not None and "日落大道" in reply and "指定视频音源" in reply
        assert finder_bus.invocations[-1][2]["candidate_id"] == f"bilibili_public:{BV_SUNSET}"
        assert submitted_jobs[-1][0] == "rvc_cover"
        assert submitted_jobs[-1][1]["title"] == "日落大道"
        assert submitted_jobs[-1][1]["artist"] == "梁博"
        assert submitted_jobs[-1][1]["inbox_file_id"] == "inbox-bv-1"

        # 2) /学歌 with invalid URL fails before song_finder or Colab
        before_finder = len(finder_bus.invocations)
        before_jobs = len(submitted_jobs)
        bad_reply = await svc.command(_owner_dm("/学歌 日落大道 https://evil.example/video/123"))
        assert bad_reply is not None and "格式无效" in bad_reply
        assert len(finder_bus.invocations) == before_finder
        assert len(submitted_jobs) == before_jobs

        # 3) Owner-chat action with fallback BV from message text -> song_finder -> Colab
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "日落大道", "artist": "梁博"}),
            ),
            context_message=_owner_dm(f"哈基米帮我用 {BV_SUNSET} 学一下日落大道"),
        )
        assert finder_bus.invocations[-1][2]["candidate_id"] == f"bilibili_public:{BV_SUNSET}"
        assert len(submitted_jobs) == 2
        assert submitted_jobs[-1][2] == "owner_chat"
        assert submitted_jobs[-1][1]["inbox_file_id"] == "inbox-bv-2"
    finally:
        await svc.stop()


async def test_consecutive_song_prep_failures_not_swallowed_by_alert_cooldown(
    settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two source_not_found failures within the 6h cooldown both enqueue owner DM alerts."""
    s = _colab_settings(settings).model_copy(
        update={
            "bot_qq_id": "10000",
            "owner_qq_id": "20000",
            "proactive_dm_enabled": True,
            "proactive_alert_cooldown_seconds": 21600,
        }
    )
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        await svc.world_state.initialize()
        await svc.life_engine.initialize()
        await svc.songs.initialize()
        spy = _SpySongs(reject_with="source_not_found")
        monkeypatch.setattr(svc, "songs", spy)
        assert svc.proactive.configured and svc.proactive.delivery_enabled

        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "日落大道", "artist": "梁博"}),
            ),
            context_message=_owner_dm("帮我学日落大道"),
        )
        await svc._run_owner_chat_action(
            ChatActionTrigger(
                action_name="song_studio.learn_song",
                arguments_json=json.dumps({"title": "枝垂樱", "artist": "Anna"}),
            ),
            context_message=_owner_dm("帮我学枝垂樱"),
        )

        rows = await svc.store.all(
            "SELECT alert_key FROM alert_cooldown WHERE alert_key LIKE ? ORDER BY queued_at",
            ("%:song_prep_source_not_found_%",),
        )
        assert len(rows) == 2
        assert rows[0][0] != rows[1][0]
        pending = await svc.store.all(
            "SELECT id FROM pending_owner_dms WHERE kind='alert' AND status='pending'"
        )
        assert len(pending) == 2
    finally:
        await svc.stop()
