import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from hakimi.gemini import GeminiGateway
from hakimi.security import Rejected
from hakimi.store import Store
from hakimi.video_policy import VideoWatchConfig
from hakimi.video_watch import VideoWatch, explicitly_visual, guard_call
from tests.fakes import FakeGateway
from tests.test_sdk_contract import decision_response, interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair

BV = "BV1xx411c7mD"


class Downloader:
    def __init__(self, path):
        self.path = path
        self.calls = []
        self.cleaned = 0
        self.stale_cleaned = 0
        self.error = None
        self.hook = None

    async def cleanup_stale(self):
        self.stale_cleaned += 1

    @asynccontextmanager
    async def download(self, bvid, **kwargs):
        self.calls.append((bvid, kwargs))
        try:
            await guard_call(kwargs["guard"])
            if self.hook:
                await self.hook()
            await guard_call(kwargs["guard"])
            if self.error:
                raise Rejected(self.error)
            yield SimpleNamespace(path=self.path, duration=60, bytes=2048)
        finally:
            self.cleaned += 1


class Gateway(FakeGateway):
    def __init__(self):
        super().__init__()
        self.video_calls = []
        self.video_error = None
        self.video_hook = None

    async def watch_video(self, path, payload, subject, **kwargs):
        await guard_call(kwargs["before_call"])
        self.video_calls.append((path, payload, subject, kwargs))
        if self.video_hook:
            await self.video_hook()
        await guard_call(kwargs["before_call"])
        if self.video_error:
            raise Rejected(self.video_error)
        return "画面里一只猫抬起了爪子，音轨是轻音乐。"


@pytest.fixture
async def rig(settings, store, tmp_path):
    clock = [datetime(2026, 11, 14, 15, 59, tzinfo=UTC).timestamp()]
    settings.enable_video_file_watch = False
    settings.bot_timezone = "Asia/Shanghai"
    gateway = Gateway()
    downloader = Downloader(tmp_path / "isolated.mp4")
    watcher = SimpleNamespace(
        credentials_epoch=0,
        creds={"sessdata": "test-only-account-cookie", "bili_jct": "csrf", "buvid3": "device"},
        blocked_until=0,
        risks=[],
    )

    def ensure():
        if watcher.blocked_until > clock[0]:
            raise Rejected("bili_account_cooling_down")

    async def risk(reason):
        watcher.blocked_until = clock[0] + 43200
        watcher.risks.append(reason)
        raise Rejected(reason)

    watcher._ensure_current = ensure
    watcher._risk = risk
    svc = SimpleNamespace(s=settings, store=store, ai=gateway, bili_watcher=watcher, secrets=[])
    watch = VideoWatch(svc, downloader=downloader, clock=lambda: clock[0])
    await watch.initialize()
    await watch.set_config(VideoWatchConfig(enabled=True))
    return SimpleNamespace(
        watch=watch, svc=svc, gateway=gateway, downloader=downloader, clock=clock
    )


def material(subtitle="", duration=60, complete=True):
    return {
        "bvid": BV,
        "title": "公开猫猫视频",
        "description": "一只猫探索纸盒。",
        "duration": duration,
        "subtitle_excerpt": subtitle,
        "subtitle_complete": complete,
        "subtitle_status": "complete" if complete else "truncated",
        "hot_comments_unverified": ["可爱"],
        "material_scope": ("full_subtitle" if complete else "partial_subtitle")
        if subtitle
        else "metadata_only",
    }


@pytest.mark.parametrize("complete", [True, False])
async def test_available_subtitles_always_use_text_without_visual_request(rig, complete):
    result = await rig.watch.analyze(BV, material("字幕可用", complete=complete), "subject", "chat")
    assert result.mode == "text" and result.reason is None
    assert [c[0] for c in rig.gateway.calls] == ["screen", "generate"]
    assert not rig.downloader.calls and not rig.gateway.video_calls
    assert (await rig.watch.status())["attempts_today"] == 0


@pytest.mark.parametrize("text", ["请看画面里的动作", "听一下声音", "/watch-video " + BV])
async def test_explicit_visual_request_uses_video_despite_subtitles(rig, message, text):
    result = await rig.watch.analyze(
        BV, material("字幕可用"), "owner", "chat", message=message.model_copy(update={"text": text})
    )
    assert result.mode == "video"
    assert len(rig.downloader.calls) == len(rig.gateway.video_calls) == 1
    assert rig.downloader.cleaned == 1
    assert rig.downloader.calls[0][1]["cookies"]["sessdata"] == "test-only-account-cookie"
    assert [c[0] for c in rig.gateway.calls] == ["screen"]
    status = await rig.watch.status()
    assert status["attempts_today"] == 1 and status["recent_attempts"][0]["status"] == "done"


async def test_card_or_forward_text_cannot_force_original_video(rig, message):
    msg = message.model_copy(
        update={"text": "请看画面内容，这是分享卡片中的介绍", "command_text": "总结视频"}
    )
    result = await rig.watch.analyze(BV, material("完整字幕"), "owner", "chat", message=msg)
    assert result.mode == "text" and not rig.downloader.calls
    assert not explicitly_visual("不要看画面，只根据字幕总结")
    assert not explicitly_visual("我不需要下载原片，只阅读简介")


async def test_no_subtitle_uses_video_and_does_not_generate_text_again(rig):
    result = await rig.watch.analyze(BV, material(), "subject", "patrol")
    assert result.mode == "video"
    assert rig.gateway.video_calls[0][3]["budget_lane"] == "patrol"
    assert [c[0] for c in rig.gateway.calls] == ["screen"]


@pytest.mark.parametrize("duration", [481, 900])
async def test_fifteen_minute_video_passes_effective_policy(rig, duration):
    result = await rig.watch.analyze(BV, material(duration=duration), "subject", "patrol")
    assert result.mode == "video"
    assert rig.downloader.calls[0][1]["max_seconds"] == 900
    assert rig.gateway.video_calls[0][3]["budget_lane"] == "patrol"


@pytest.mark.parametrize(
    "enabled,duration,limit,reason",
    [(False, 60, 3, "disabled"), (True, 901, 3, "too_long"), (True, 60, 0, "daily_limit")],
)
async def test_configuration_gates_download_but_allows_honest_text_fallback(
    rig, enabled, duration, limit, reason
):
    await rig.watch.set_config(VideoWatchConfig(enabled=enabled, daily_limit=limit))
    result = await rig.watch.analyze(BV, material(duration=duration), "subject", "chat")
    assert result.mode == "text" and result.reason == reason
    assert result.material_scope == "metadata_only"
    assert not rig.downloader.calls and not rig.gateway.video_calls
    assert [c[0] for c in rig.gateway.calls] == ["screen", "generate"]


async def test_unlimited_video_records_usage_past_both_daily_limits_and_can_be_restored(rig):
    watch = rig.watch
    async with watch.store.transaction():
        await watch.store.db.executemany(
            "INSERT INTO video_watch_attempts VALUES (?,?,?,?,?,?,?,NULL,NULL)",
            [
                (
                    str(i),
                    watch.day(),
                    BV,
                    "subject",
                    "done" if i < 23 else "failed",
                    None if i < 23 else "download_format",
                    watch.clock(),
                )
                for i in range(85)
            ],
        )
    await watch.set_config(VideoWatchConfig(enabled=True, daily_limit="unlimited"))
    restored = VideoWatch(rig.svc, downloader=rig.downloader, clock=watch.clock)
    await restored.initialize()
    for lane in ("chat", "patrol"):
        assert (await restored.analyze(BV, material(), "subject", lane)).mode == "video"
    status = await restored.status()
    assert status["config"]["daily_limit"] == "unlimited"
    assert status["attempts_today"] == 25 and status["remaining_today"] is None

    await restored.set_config(VideoWatchConfig(enabled=True, daily_limit=20))
    assert (await restored.analyze(BV, material(), "subject", "chat")).reason == "daily_limit"
    assert (await restored.status())["remaining_today"] == 0
    await restored.set_config(VideoWatchConfig(enabled=True, daily_limit="unlimited"))
    await watch.store.db.execute("INSERT INTO meta VALUES ('budget_overrun','1')")
    with pytest.raises(Rejected, match="budget_hard_stop"):
        await restored.analyze(BV, material(), "subject", "chat")
    assert len(rig.downloader.calls) == 2


async def test_daily_three_attempts_shared_across_users_and_persist_on_reload(rig):
    for n in range(3):
        assert (await rig.watch.analyze(BV, material(), f"subject-{n}", "chat")).mode == "video"
    restored = VideoWatch(rig.svc, downloader=rig.downloader, clock=lambda: rig.clock[0])
    await restored.initialize()
    result = await restored.analyze(BV, material(), "fourth-user", "chat")
    assert result.reason == "daily_limit"
    assert len(rig.downloader.calls) == 3
    assert (await restored.status())["attempts_today"] == 3
    assert restored.config.enabled and restored.overridden
    # It is 23:59 on the 14th in UTC+8, while still 15:59 UTC.
    assert restored.day() == "2026-11-14"
    rig.clock[0] += 120
    assert restored.day() == "2026-11-15"
    assert (await restored.analyze(BV, material(), "subject", "chat")).mode == "video"
    assert (await restored.status())["attempts_today"] == 1


async def test_crashed_working_attempt_keeps_its_daily_quota(rig):
    async with rig.svc.store.transaction():
        await rig.svc.store.db.execute(
            "INSERT INTO video_watch_attempts VALUES ('crash',?,?,?,'working',NULL,?,NULL,NULL)",
            (rig.watch.day(), BV, "subject", rig.clock[0]),
        )
    restored = VideoWatch(rig.svc, downloader=rig.downloader, clock=lambda: rig.clock[0])
    await restored.initialize()
    status = await restored.status()
    assert status["attempts_today"] == 1
    assert status["recent_attempts"][0]["status"] == "uncertain"
    assert status["recent_attempts"][0]["reason"] == "interrupted"


async def test_only_one_video_download_can_run_at_a_time(rig):
    entered, resume = asyncio.Event(), asyncio.Event()

    async def hold():
        entered.set()
        await resume.wait()

    rig.downloader.hook = hold
    task = asyncio.create_task(rig.watch.analyze(BV, material(), "first", "chat"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        second = await rig.watch.analyze(BV, material(), "second", "chat")
        assert second.mode == "text" and second.reason == "busy"
        assert len(rig.downloader.calls) == 1
        resume.set()
        assert (await task).mode == "video"
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("failure", ["budget", "admission", "upstream_guard"])
async def test_hard_preconditions_fail_before_any_model_or_download(rig, message, failure):
    msg, guard = message, None
    if failure == "budget":
        async with rig.svc.store.transaction():
            await rig.svc.store.db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('budget_overrun','1')"
            )
    elif failure == "admission":
        msg = message.model_copy(update={"user_id": "98765", "conversation_id": "98765"})
    else:

        def guard():
            return False

    with pytest.raises(Rejected):
        await rig.watch.analyze(BV, material(), "subject", "chat", message=msg, guard=guard)
    assert not rig.gateway.calls and not rig.gateway.video_calls and not rig.downloader.calls
    assert (await rig.watch.status())["attempts_today"] == 0


@pytest.mark.parametrize("code", ["video_download_risk", "video_download_cookie_expired"])
async def test_download_risk_cools_account_and_summarizes_screened_text(rig, code):
    rig.downloader.error = code
    result = await rig.watch.analyze(BV, material(), "subject", "chat")
    assert result.mode == "text" and result.reason == "risk"
    assert result.material_scope == "metadata_only"
    assert rig.svc.bili_watcher.blocked_until == rig.clock[0] + 43200
    assert len(rig.svc.bili_watcher.risks) == 1
    assert [c[0] for c in rig.gateway.calls] == ["screen", "generate"]
    assert not rig.gateway.video_calls
    assert rig.downloader.cleaned == 1
    status = await rig.watch.status()
    assert status["recent_attempts"][0]["reason"] == "risk"
    assert status["attempts_today"] == 1


@pytest.mark.parametrize(
    "code,reason",
    [
        ("video_download_failed", "download_failed"),
        ("video_file_upload_failed", "files_unavailable"),
        ("video_processing_failed", "files_unavailable"),
    ],
)
async def test_failed_video_summarizes_same_screened_material_and_cleans(rig, code, reason):
    if code.startswith("video_download"):
        rig.downloader.error = code
    else:
        rig.gateway.video_error = code
    result = await rig.watch.analyze(BV, material(), "subject", "chat")
    assert result.mode == "text" and result.reason == reason
    assert [c[0] for c in rig.gateway.calls] == ["screen", "generate"]
    assert rig.gateway.calls[0][1] == rig.gateway.calls[1][1]
    assert rig.downloader.cleaned == 1
    assert (await rig.watch.status())["recent_attempts"][0]["reason"] == reason


async def test_existing_cooldown_uses_existing_metadata_without_download(rig):
    rig.svc.bili_watcher.blocked_until = rig.clock[0] + 43200
    result = await rig.watch.analyze(BV, material(), "subject", "chat")
    assert result.mode == "text" and result.reason == "risk"
    assert not rig.downloader.calls
    assert [c[0] for c in rig.gateway.calls] == ["screen", "generate"]


@pytest.mark.parametrize("code", ["prompt_injection", "content_blocked", "budget_exhausted"])
async def test_video_safety_rejection_is_never_retried_as_text(rig, code):
    rig.gateway.video_error = code
    with pytest.raises(Rejected, match=code):
        await rig.watch.analyze(BV, material(), "subject", "chat")
    assert [c[0] for c in rig.gateway.calls] == ["screen"]
    assert rig.downloader.cleaned == 1
    assert (await rig.watch.status())["recent_attempts"][0]["status"] == "failed"


async def test_source_injection_does_not_reach_downloader(rig):
    rig.gateway.block_purpose = "source"
    with pytest.raises(Rejected, match="content_blocked"):
        await rig.watch.analyze(BV, material(), "subject", "chat")
    assert not rig.downloader.calls and not rig.gateway.video_calls
    assert (await rig.watch.status())["attempts_today"] == 0


@pytest.mark.parametrize("phase", ["download", "model"])
@pytest.mark.parametrize("change", ["permission", "config", "credentials"])
async def test_hot_revocation_stops_work_and_cleans_downloader(rig, message, phase, change):
    msg = message.model_copy(update={"user_id": "30000", "conversation_id": "30000"})

    async def update():
        if change == "permission":
            await rig.svc.store.runtime.change_admission("allowed_users", "remove", "30000")
        elif change == "config":
            await rig.watch.set_config(VideoWatchConfig(enabled=False))
            await rig.watch.set_config(VideoWatchConfig(enabled=True))
        else:
            rig.svc.bili_watcher.credentials_epoch += 1

    if phase == "download":
        rig.downloader.hook = update
    else:
        rig.gateway.video_hook = update
    with pytest.raises(Rejected, match="video_watch_invalidated"):
        await rig.watch.analyze(BV, material(), "subject", "chat", message=msg)
    assert rig.downloader.cleaned == 1
    assert not any(c[0] == "generate" for c in rig.gateway.calls)
    if phase == "download":
        assert not rig.gateway.video_calls
    assert (await rig.watch.status())["recent_attempts"][0]["reason"] == "request_rejected"


async def test_runtime_reset_restores_environment_without_releasing_daily_usage(rig):
    await rig.watch.analyze(BV, material(), "subject", "chat")
    saved = await rig.watch.set_config(
        VideoWatchConfig(enabled=True, max_seconds=120, daily_limit=2)
    )
    assert saved["config"]["max_seconds"] == 120 and saved["source"] == "sqlite"
    reset = await rig.watch.set_config(None)
    assert reset["config"]["enabled"] is False and reset["source"] == "env"
    assert reset["attempts_today"] == 1


async def test_remote_cleanup_backlog_blocks_another_upload(rig):
    async with rig.svc.store.transaction():
        await rig.svc.store.db.execute("CREATE TABLE gemini_video_files (id TEXT PRIMARY KEY)")
        await rig.svc.store.db.executemany(
            "INSERT INTO gemini_video_files VALUES (?)", [(str(i),) for i in range(3)]
        )
    result = await rig.watch.analyze(BV, material(), "subject", "chat")
    assert result.mode == "text" and result.reason == "cleanup_pending"
    assert not rig.downloader.calls


async def test_config_and_quota_survive_actual_sqlite_close_reopen(rig):
    await rig.watch.set_config(VideoWatchConfig(enabled=True, max_seconds=120, daily_limit=1))
    await rig.watch.analyze(BV, material(), "subject", "chat")
    await rig.svc.store.close()
    reopened = Store(rig.svc.s)
    await reopened.open()
    try:
        rig.svc.store = reopened
        restored = VideoWatch(rig.svc, downloader=rig.downloader, clock=lambda: rig.clock[0])
        await restored.initialize()
        assert restored.config == VideoWatchConfig(enabled=True, max_seconds=120, daily_limit=1)
        assert (await restored.status())["remaining_today"] == 0
        assert (await restored.analyze(BV, material(), "new-user", "chat")).reason == "daily_limit"
        assert len(rig.downloader.calls) == 1
    finally:
        await reopened.close()


@pytest.mark.parametrize("phase", ["download", "model"])
async def test_cancellation_cleans_download_and_retains_uncertain_attempt(rig, phase):
    entered = asyncio.Event()

    async def pause():
        entered.set()
        await asyncio.Future()

    if phase == "download":
        rig.downloader.hook = pause
    else:
        rig.gateway.video_hook = pause
    task = asyncio.create_task(rig.watch.analyze(BV, material(), "subject", "chat"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.downloader.cleaned == 1
    status = await rig.watch.status()
    assert status["attempts_today"] == 1
    assert status["recent_attempts"][0]["status"] == "uncertain"
    assert status["recent_attempts"][0]["reason"] == "interrupted"


@pytest.mark.parametrize("phase", ["source", "generation"])
async def test_real_gateway_slot_wait_rechecks_admission_before_dispatch(
    rig, message, sdk_pair, phase
):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json=decision_response()
            if request.url.path.endswith("decisions")
            else interaction_response(),
        )

    gateway = GeminiGateway(rig.svc.s, rig.svc.store, *sdk_pair(handler))
    gateway.slots = asyncio.Semaphore(1)
    rig.svc.ai = gateway
    original_call = gateway._call
    entered = asyncio.Event()
    held = [False]

    async def blocked_call(*args, **kwargs):
        model_lane = args[2]
        target = "decision" if phase == "source" else "hydrogen"
        if model_lane == target and not held[0]:
            # Simulate the only provider slot being occupied by an unrelated request.
            await gateway.slots.acquire()
            held[0] = True
            entered.set()
        return await original_call(*args, **kwargs)

    gateway._call = blocked_call
    friend = message.model_copy(update={"user_id": "30000", "conversation_id": "30000"})
    task = asyncio.create_task(
        rig.watch.analyze(BV, material("完整字幕"), "friend", "chat", message=friend)
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await rig.svc.store.runtime.change_admission("allowed_users", "remove", "30000")
        gateway.slots.release()
        with pytest.raises(Rejected, match="video_watch_invalidated"):
            await asyncio.wait_for(task, 3)
        assert [r.url.path for r in requests] == (
            [] if phase == "source" else ["/v1beta/decisions"]
        )
        assert not rig.downloader.calls
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await gateway.close()


async def test_local_download_failures_keep_daily_quota_and_preserve_reasons(rig):
    rig.downloader.error = "video_download_format"
    first = await rig.watch.analyze(BV, material(), "subject-1", "chat")
    assert first.mode == "text" and first.reason == "download_format"

    rig.clock[0] += 1
    rig.downloader.error = "video_download_size"
    second = await rig.watch.analyze(BV, material(), "subject-2", "chat")
    assert second.mode == "text" and second.reason == "download_size"

    status = await rig.watch.status()
    assert status["attempts_today"] == 0 and status["remaining_today"] == 3
    assert [a["reason"] for a in status["recent_attempts"][:2]] == [
        "download_size",
        "download_format",
    ]

    rig.downloader.error = None
    rig.gateway.video_error = "video_file_upload_failed"
    third = await rig.watch.analyze(BV, material(), "subject-3", "chat")
    assert third.mode == "text" and third.reason == "files_unavailable"
    assert (await rig.watch.status())["attempts_today"] == 1


@pytest.mark.parametrize(
    "code,expected_reason",
    [
        ("video_download_cdn_http_567", "cdn_http_567"),
        ("video_download_cdn_http_403", "cdn_http_403"),
        ("video_download_cdn_http_5xx", "cdn_http_5xx"),
        ("video_download_cdn_host_blocked", "cdn_host_blocked"),
        ("video_download_no_audio_track", "no_audio_track"),
        ("video_download_timeout", "timeout"),
        ("video_download_invalid_media", "invalid_media"),
        ("video_download_part_not_found", "part_not_found"),
    ],
)
async def test_fine_grained_download_failures_record_reason_and_never_cooldown(
    rig, code, expected_reason
):
    rig.downloader.error = code
    res = await rig.watch.analyze(BV, material(), "subject", "chat")
    assert res.mode == "text" and res.reason == expected_reason
    assert rig.svc.bili_watcher.blocked_until == 0
    assert not rig.svc.bili_watcher.risks
    status = await rig.watch.status()
    assert status["attempts_today"] == 0
    assert status["recent_attempts"][0]["reason"] == expected_reason


@pytest.mark.parametrize(
    "text,expected_page",
    [
        (f"看下这个 https://www.bilibili.com/video/{BV}?p=2", 2),
        (f"旧链接 http://m.bilibili.com/video/{BV}/?p=3&from=qq", 3),
        (f"活动页 https://www.bilibili.com/festival/2026bnj?bvid={BV}&p=4", 4),
        (f"普通链接 https://www.bilibili.com/video/{BV}", 1),
    ],
)
async def test_multipart_page_extracted_and_passed_to_downloader(rig, message, text, expected_page):
    msg = message.model_copy(update={"text": text})
    res = await rig.watch.analyze(BV, material(), "owner", "chat", message=msg)
    assert res.mode == "video"
    call_kwargs = rig.downloader.calls[-1][1]
    if expected_page > 1:
        assert call_kwargs.get("page") == expected_page
    else:
        assert "page" not in call_kwargs


def test_extract_video_page_handles_invalid_ports_without_crashing():
    from hakimi.video_watch import extract_video_page

    assert extract_video_page(f"http://www.bilibili.com:99999/video/{BV}?p=3", BV) == 1
    assert extract_video_page(f"https://www.bilibili.com:abc/video/{BV}?p=4", BV) == 1
    assert (
        extract_video_page(
            f"http://www.bilibili.com:99999/video/{BV}?p=9 https://www.bilibili.com/video/{BV}?p=5",
            BV,
        )
        == 5
    )


class _FakeNasTransport:
    def __init__(self, *, connected: bool = True, capabilities=None, handler=None):
        self._connected = connected
        self.capabilities = (
            [
                "bili.video_fetch",
                "bili.media_chunk",
                "bili.media_release",
                "bili.video_storyboard",
            ]
            if capabilities is None
            else list(capabilities)
        )
        self.handler = handler
        self.calls = []

    def connected(self) -> bool:
        return self._connected

    async def call(self, action: str, params: dict, **kwargs) -> dict:
        self.calls.append((action, params, kwargs.get("timeout")))
        if self.handler is None:
            raise Rejected("node_disconnected")
        res = self.handler(action, params)
        if asyncio.iscoroutine(res):
            return await res
        return res


async def test_video_watch_config_nas_fields_backward_compat_and_status(rig):
    legacy = VideoWatchConfig.model_validate(
        {"enabled": True, "max_seconds": 600, "daily_limit": 2}
    )
    assert legacy.prefer_nas_media is True
    assert legacy.allow_long_audio_keyframes is True
    assert legacy.max_audio_seconds == 1800

    assert (await rig.watch.status())["nas_media_ready"] is False
    rig.svc.node_transport = _FakeNasTransport(
        connected=True, capabilities=["bili.video_storyboard"]
    )
    assert (await rig.watch.status())["nas_media_ready"] is False
    rig.svc.node_transport = _FakeNasTransport(connected=True)
    assert (await rig.watch.status())["nas_media_ready"] is True
    rig.svc.node_transport._connected = False
    assert (await rig.watch.status())["nas_media_ready"] is False


async def test_nas_video_mp4_chunked_sha256_verify_and_release(rig, monkeypatch):
    import base64
    import hashlib

    raw_mp4 = b"\x00\x00\x00\x18ftypmp42" + (b"V" * 1200)
    digest = hashlib.sha256(raw_mp4).hexdigest()
    mid = "a" * 32
    chunks = [raw_mp4[:700], raw_mp4[700:]]
    released = []

    def handler(action, params):
        if action == "bili.video_fetch":
            assert params["bvid"] == BV
            assert params["mode"] == "auto"
            return {
                "media_id": mid,
                "mode": "video_mp4",
                "duration": 95.0,
                "byte_size": len(raw_mp4),
                "sha256": digest,
                "mime_type": "video/mp4",
                "total_chunks": len(chunks),
                "chunk_size": 700,
            }
        if action == "bili.media_chunk":
            seq = params["seq"]
            return {
                "media_id": mid,
                "seq": seq,
                "data_b64": base64.b64encode(chunks[seq]).decode("ascii"),
                "bytes": len(chunks[seq]),
                "eof": seq == len(chunks) - 1,
            }
        if action == "bili.media_release":
            released.append(params["media_id"])
            return {"media_id": mid, "released": True}
        raise AssertionError(f"Unexpected action: {action}")

    rig.svc.node_transport = _FakeNasTransport(handler=handler)
    verified_paths = []

    async def fake_verify(path, max_seconds):
        assert path.read_bytes() == raw_mp4
        assert max_seconds == 900
        verified_paths.append(path)
        return 95.0

    monkeypatch.setattr(rig.watch, "_verify_nas_mp4", fake_verify)

    res = await rig.watch.analyze(BV, material(duration=95), "subject", "chat")
    assert res.mode == "nas_video" and res.reason is None
    assert not rig.downloader.calls
    assert released == [mid]
    assert len(rig.gateway.video_calls) == 1
    assert rig.gateway.video_calls[0][3]["duration"] == 95.0
    # Temp file cleaned up after watch_video completes
    assert not verified_paths[0].exists()
    status = await rig.watch.status()
    assert status["attempts_today"] == 1
    assert status["recent_attempts"][0]["status"] == "done"


async def test_nas_audio_keyframes_long_video_screens_and_generates(rig):
    import base64
    import hashlib

    from hakimi.audio_media import ModelAudio
    from hakimi.media import ModelImage

    raw_mp3 = b"ID3-nas-audio-payload" * 40
    digest = hashlib.sha256(raw_mp3).hexdigest()
    sb_bytes = b"\xff\xd8\xff\xe0storyboard-jpeg" + b"0" * 64
    mid = "b" * 32
    released = []

    def handler(action, params):
        if action == "bili.video_fetch":
            assert params["mode"] == "audio_keyframes"
            assert params["max_audio_seconds"] == 1800
            return {
                "media_id": mid,
                "mode": "audio_keyframes",
                "duration": 1200.0,
                "byte_size": len(raw_mp3),
                "sha256": digest,
                "mime_type": "audio/mp3",
                "total_chunks": 1,
                "chunk_size": 524_288,
                "storyboard_b64": base64.b64encode(sb_bytes).decode("ascii"),
                "storyboard_bytes": len(sb_bytes),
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
            released.append(params["media_id"])
            return {"media_id": mid, "released": True}
        raise AssertionError(f"Unexpected action: {action}")

    rig.svc.node_transport = _FakeNasTransport(handler=handler)
    res = await rig.watch.analyze(BV, material(duration=1200), "subject", "patrol")
    assert res.mode == "nas_audio_keyframes" and res.reason is None
    assert not rig.downloader.calls
    assert released == [mid]
    assert [c[0] for c in rig.gateway.calls] == ["screen", "screen", "generate"]
    audio_screen = rig.gateway.calls[1]
    assert audio_screen[1] == {"nas_audio_bvid": BV}
    assert audio_screen[3]["purpose"] == "source"
    assert len(audio_screen[3]["audios"]) == 1
    assert isinstance(audio_screen[3]["audios"][0], ModelAudio)
    assert len(audio_screen[3]["images"]) == 1

    gen_call = rig.gateway.calls[2]
    assert gen_call[1]["analysis_mode"] == "nas_audio_keyframes"
    assert gen_call[3]["summary"] is True
    assert len(gen_call[3]["audios"]) == 1
    assert isinstance(gen_call[3]["audios"][0], ModelAudio)
    assert len(gen_call[3]["images"]) == 1
    assert isinstance(gen_call[3]["images"][0], ModelImage)


async def test_nas_sha256_mismatch_releases_slot_and_falls_back_to_local_downloader(rig):
    import base64

    mid = "c" * 32
    released = []

    def handler(action, params):
        if action == "bili.video_fetch":
            return {
                "media_id": mid,
                "mode": "video_mp4",
                "duration": 60.0,
                "byte_size": 10,
                "sha256": "0" * 64,
                "mime_type": "video/mp4",
                "total_chunks": 1,
                "chunk_size": 524_288,
            }
        if action == "bili.media_chunk":
            return {
                "media_id": mid,
                "seq": 0,
                "data_b64": base64.b64encode(b"0123456789").decode("ascii"),
                "bytes": 10,
                "eof": True,
            }
        if action == "bili.media_release":
            released.append(params["media_id"])
            return {"media_id": mid, "released": True}
        raise AssertionError(f"Unexpected action: {action}")

    rig.svc.node_transport = _FakeNasTransport(handler=handler)
    res = await rig.watch.analyze(BV, material(duration=60), "subject", "chat")
    assert res.mode == "video"
    assert released == [mid]
    assert len(rig.downloader.calls) == 1


async def test_nas_cancellation_mid_chunk_always_calls_media_release(rig):
    mid = "d" * 32
    entered = asyncio.Event()
    released = []

    async def handler(action, params):
        if action == "bili.video_fetch":
            return {
                "media_id": mid,
                "mode": "video_mp4",
                "duration": 60.0,
                "byte_size": 20,
                "sha256": "e" * 64,
                "mime_type": "video/mp4",
                "total_chunks": 2,
                "chunk_size": 10,
            }
        if action == "bili.media_chunk":
            entered.set()
            await asyncio.Future()
        if action == "bili.media_release":
            released.append(params["media_id"])
            return {"media_id": mid, "released": True}
        raise AssertionError(f"Unexpected action: {action}")

    rig.svc.node_transport = _FakeNasTransport(handler=handler)
    task = asyncio.create_task(rig.watch.analyze(BV, material(duration=60), "subject", "chat"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released == [mid]
    assert not rig.downloader.calls


async def test_nas_risk_cools_account_without_local_fallback_and_respects_config_flags(rig):
    rig.svc.node_transport = _FakeNasTransport(
        handler=lambda action, _params: (_ for _ in ()).throw(Rejected("bili_account_risk"))
    )
    res = await rig.watch.analyze(BV, material(duration=60), "subject", "chat")
    assert res.mode == "text" and res.reason == "risk"
    assert rig.svc.bili_watcher.blocked_until == rig.clock[0] + 43200
    assert not rig.downloader.calls

    # Reset cooldown and test prefer_nas_media=False bypasses NAS directly to local downloader
    rig.svc.bili_watcher.blocked_until = 0
    rig.svc.node_transport.calls.clear()
    await rig.watch.set_config(VideoWatchConfig(enabled=True, prefer_nas_media=False))
    res2 = await rig.watch.analyze(BV, material(duration=60), "subject", "chat")
    assert res2.mode == "video"
    assert not rig.svc.node_transport.calls
    assert len(rig.downloader.calls) == 1
