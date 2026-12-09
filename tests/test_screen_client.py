"""Unit and end-to-end tests for Windows screen_client and cross-platform voice upgrades."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from PIL import Image, ImageDraw

from hakimi.config import Settings
from hakimi.screen_watch import ScreenWatch
from hakimi.store import Store
from screen_client.capture import CaptureBackend, match_window
from screen_client.cli import ScreenWatchRunner, check_ws, run_list_windows
from screen_client.config import (
    ScreenClientConfig,
    is_lan_or_private_ws_url,
    load_screen_config,
    sanitize_screen_text,
)
from screen_client.diff_engine import (
    FrameDiffEngine,
    compute_change_score,
    compute_thumbnail,
    encode_jpeg_b64,
)
from screen_client.overlay import DesktopSubtitleOverlay
from screen_client.privacy import PrivacyGuard, WindowRect, WindowSnapshot, rect_overlap_ratio
from screen_client.ws_client import ScreenWsClient
from voice_client.audio import (
    RawStreamAudioPlayer,
    SoundDeviceMicCapture,
    create_mic_capture,
    list_audio_devices,
)
from voice_client.companion_ws import _resolve_ws_proxy


def _make_img(
    color: tuple[int, int, int],
    *,
    size: tuple[int, int] = (640, 360),
    accent_box: tuple[int, int, int, int, tuple[int, int, int]] | None = None,
) -> Image.Image:
    img = Image.new("RGB", size, color)
    if accent_box is not None:
        x1, y1, x2, y2, c = accent_box
        ImageDraw.Draw(img).rectangle([x1, y1, x2, y2], fill=c)
    return img


def test_screen_config_loading_and_secret_sanitization(tmp_path: Path) -> None:
    env_file = tmp_path / "screen.env"
    token = "a" * 48
    env_file.write_text(
        "\n".join(
            [
                "SCREEN_WS_URL=ws://192.168.50.116:12149/ws/screen/supersecretpathsegment1234567890",
                "SCREEN_WS_FALLBACK_URL=wss://qq.example.com/ws/screen/supersecretpathsegment1234567890",
                f"SCREEN_WS_TOKEN={token}",
                "SCREEN_GAME_TITLE=明日方舟·卫戍协议",
                "SCREEN_WINDOW_TITLE=MuMuPlayer",
                "SCREEN_PRIVACY_BLACKLIST=mysecretapp,公司内网",
                "SCREEN_OVERLAY_POSITION=top_right",
            ]
        ),
        encoding="utf-8",
    )
    cfg = load_screen_config(env_file=env_file, environ={})
    cfg.require_ws()
    assert cfg.candidate_urls() == [
        "ws://192.168.50.116:12149/ws/screen/supersecretpathsegment1234567890",
        "wss://qq.example.com/ws/screen/supersecretpathsegment1234567890",
    ]
    assert cfg.game_title == "明日方舟·卫戍协议"
    assert cfg.window_title == "MuMuPlayer"
    assert cfg.privacy_blacklist == ("mysecretapp", "公司内网")
    assert cfg.overlay_position == "top_right"

    assert is_lan_or_private_ws_url("ws://192.168.50.116:12149/ws/screen/abc") is True
    assert is_lan_or_private_ws_url("ws://100.64.0.1:12149/ws/screen/abc") is True
    assert is_lan_or_private_ws_url("wss://qq.example.com/ws/screen/abc") is False

    redacted = sanitize_screen_text(
        f"connect failed {cfg.ws_url} bearer={token}",
        cfg,
    )
    assert token not in redacted
    assert "supersecretpathsegment1234567890" not in redacted
    assert "<REDACTED>" in redacted
    assert "/ws/screen/<SECRET>" in redacted


def test_privacy_guard_fail_closed_rules() -> None:
    guard = PrivacyGuard(extra_blacklist=("secrettool",))
    game = WindowSnapshot(
        hwnd=100,
        title="明日方舟 - MuMu模拟器12",
        process_name="MuMuPlayer.exe",
        rect=WindowRect(100, 100, 1280, 720),
        is_minimized=False,
        is_foreground=True,
    )
    # Normal foreground game -> allowed
    dec = guard.evaluate(game, game)
    assert dec.allowed is True
    assert dec.should_pause is False

    # Manual boss key -> always paused
    dec_manual = guard.evaluate(game, game, manual_paused=True)
    assert dec_manual.allowed is False
    assert dec_manual.should_pause is True
    assert dec_manual.reason == "manual_pause"

    # Sensitive foreground (WeChat / Vaultwarden / custom) -> auto pause
    wechat = WindowSnapshot(
        hwnd=200,
        title="微信",
        process_name="WeChat.exe",
        rect=WindowRect(200, 200, 800, 600),
        is_foreground=True,
    )
    dec_chat = guard.evaluate(game, wechat)
    assert dec_chat.allowed is False
    assert dec_chat.should_pause is True
    assert dec_chat.reason.startswith("sensitive_foreground:")

    custom = WindowSnapshot(
        hwnd=201,
        title="Internal SecretTool",
        process_name="app.exe",
        rect=WindowRect(0, 0, 500, 400),
        is_foreground=True,
    )
    assert guard.evaluate(game, custom).allowed is False

    # Non-sensitive foreground overlapping > 15% of game window -> paused to prevent leak
    browser_overlap = WindowSnapshot(
        hwnd=300,
        title="维基百科 - Edge",
        process_name="msedge.exe",
        rect=WindowRect(200, 200, 900, 600),
        is_foreground=True,
    )
    assert rect_overlap_ratio(game.rect, browser_overlap.rect) > 0.4
    dec_occ = guard.evaluate(game, browser_overlap)
    assert dec_occ.allowed is False
    assert dec_occ.reason == "target_occluded"

    # Side-by-side non-overlapping non-sensitive window -> allowed unless pause_on_unfocused=True
    side_browser = WindowSnapshot(
        hwnd=301,
        title="攻略文档 - Notepad",
        process_name="notepad.exe",
        rect=WindowRect(1450, 100, 400, 600),
        is_foreground=True,
    )
    assert guard.evaluate(game, side_browser, pause_on_unfocused=False).allowed is True
    assert guard.evaluate(game, side_browser, pause_on_unfocused=True).allowed is False

    # Minimized game -> paused
    minimized = WindowSnapshot(
        hwnd=100,
        title="明日方舟 - MuMu模拟器12",
        process_name="MuMuPlayer.exe",
        rect=WindowRect(-32000, -32000, 160, 28),
        is_minimized=True,
        is_foreground=False,
    )
    assert guard.evaluate(minimized, minimized).reason == "target_window_minimized"


def test_frame_diff_engine_zero_token_idle_and_dual_frame_highlight() -> None:
    engine = FrameDiffEngine(
        heartbeat_push_sec=4.0,
        idle_keepalive_sec=10.0,
        change_threshold=0.25,
        idle_threshold=0.03,
        max_edge=512,
        jpeg_quality=75,
        causal_lookback_sec=3.0,
    )
    img_base = _make_img((20, 30, 45))
    img_slight = _make_img((20, 30, 45), accent_box=(0, 0, 160, 120, (120, 130, 140)))
    img_boss = _make_img((230, 40, 40), accent_box=(50, 50, 580, 320, (255, 240, 120)))

    # 1. First frame always pushes 1 frame with request_commentary=False (0 Token)
    d0 = engine.ingest(img_base, now=100.0)
    assert d0 is not None
    assert d0.request_commentary is False
    assert d0.trigger_reason == "initial_sync"
    assert len(d0.frames_b64) == 1

    # Verify JPEG encoding respects max_edge and is valid JPEG
    raw = base64.b64decode(d0.frames_b64[0])
    with Image.open(io.BytesIO(raw)) as decoded:
        assert decoded.format == "JPEG"
        assert max(decoded.size) <= 512

    # 2. Static frame 1s later -> skipped completely (0 traffic, 0 Token)
    assert engine.ingest(img_base, now=101.0) is None

    # 3. Slight movement after 4.5s -> heartbeat_refresh (1 frame, request_commentary=False)
    d2 = engine.ingest(img_slight, now=104.5)
    assert d2 is not None
    assert d2.request_commentary is False
    assert d2.trigger_reason == "heartbeat_refresh"
    assert len(d2.frames_b64) == 1

    # 4. Major scene change (Boss/settlement) -> dual-frame causal bundle + request_commentary=True
    d3 = engine.ingest(img_boss, now=107.5)
    assert d3 is not None
    assert d3.request_commentary is True
    assert d3.trigger_reason == "highlight_delta"
    assert len(d3.frames_b64) == 2
    assert d3.frames_b64[0] != d3.frames_b64[1]

    # 5. Manual "look now" (F9) triggers commentary even on identical image
    d4 = engine.ingest(img_boss, now=108.5, force_commentary=True)
    assert d4 is not None
    assert d4.request_commentary is True
    assert d4.trigger_reason == "manual_look"

    # 6. Reset clears ring buffer completely
    engine.reset()
    assert engine.ring_size == 0
    assert compute_change_score(compute_thumbnail(img_base), compute_thumbnail(img_base)) == 0.0
    assert compute_change_score(compute_thumbnail(img_base), compute_thumbnail(img_boss)) > 0.5
    assert len(encode_jpeg_b64(img_base, max_edge=256)) > 100


class _InMemoryWsPair:
    """In-memory bidirectional WebSocket connecting ScreenWsClient to real ScreenWatch."""

    def __init__(self) -> None:
        self.c2s: asyncio.Queue[str | None] = asyncio.Queue()
        self.s2c: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = False

    async def client_send(self, text: str) -> None:
        await self.c2s.put(text)

    async def client_recv(self) -> str:
        item = await self.s2c.get()
        if item is None:
            raise ConnectionError("closed")
        return item

    async def server_recv(self) -> str:
        item = await self.c2s.get()
        if item is None:
            raise ConnectionError("closed")
        return item

    async def server_send(self, text: str) -> None:
        await self.s2c.put(text)

    async def close(self, code: int = 1000) -> None:
        _ = code
        if not self.closed:
            self.closed = True
            await self.c2s.put(None)
            await self.s2c.put(None)


class _ClientWsAdapter:
    def __init__(self, pair: _InMemoryWsPair) -> None:
        self._pair = pair

    async def send(self, text: str) -> None:
        await self._pair.client_send(text)

    async def recv(self) -> str:
        return await self._pair.client_recv()

    async def close(self) -> None:
        await self._pair.close()


class _FakeCaptureBackend(CaptureBackend):
    def __init__(self, windows: list[WindowSnapshot], images: list[Image.Image]) -> None:
        self._windows = list(windows)
        self._fg: WindowSnapshot | None = windows[0] if windows else None
        self._images = list(images)
        self._idx = 0

    def list_windows(self) -> list[WindowSnapshot]:
        return list(self._windows)

    def get_foreground_window(self) -> WindowSnapshot | None:
        return self._fg

    def refresh_window(self, hwnd: int) -> WindowSnapshot | None:
        for w in self._windows:
            if w.hwnd == hwnd:
                return w
        return None

    def capture_rect(self, rect: WindowRect) -> Image.Image:
        _ = rect
        img = self._images[min(self._idx, len(self._images) - 1)]
        self._idx += 1
        return img

    def capture_monitor(self, monitor_index: int = 1) -> Image.Image:
        _ = monitor_index
        return self.capture_rect(WindowRect(0, 0, 640, 360))


@pytest.mark.asyncio
async def test_screen_client_end_to_end_with_real_screen_watch_server(tmp_path: Path) -> None:
    token = "s" * 48
    settings = Settings(
        data_dir=tmp_path,
        gemini_api_key="test-gemini-key",
        encryption_key=Fernet.generate_key().decode(),
        owner_qq_id="10001",
        onebot_self_id="20002",
        screen_ws_enabled=True,
        screen_ws_token=token,
    )
    store = Store(settings)
    await store.open()

    commentaries: list[dict[str, Any]] = []

    class FakeAI:
        async def generate(self, payload: dict[str, Any], subject: str, **kwargs: Any) -> str:
            _ = payload, subject, kwargs
            return "哇这波大招开得太极限了喵！"

    class FakeService:
        secrets = [token]
        ai = FakeAI()
        voice_companion = None
        proactive = None
        world_state = None
        memory_hub = None

        def record(self, name: str) -> None:
            _ = name

    sw = ScreenWatch(settings, store, FakeService())
    await sw.initialize()
    sw.config.min_pulse_interval_seconds = 10

    pair = _InMemoryWsPair()
    server_task = asyncio.create_task(
        sw.serve(
            pair.server_recv,
            pair.server_send,
            pair.close,
            source_ip="192.168.50.187",
            adapter_id="win-screen",
            client_id="boiser-win",
        )
    )

    seen_headers: list[dict[str, str]] = []

    async def connect_factory(url: str, *, additional_headers: dict[str, str]) -> Any:
        _ = url
        seen_headers.append(dict(additional_headers))
        return _ClientWsAdapter(pair)

    cfg = ScreenClientConfig(
        ws_url="ws://192.168.50.116:12149/ws/screen/fake",
        ws_token=token,
        adapter_id="win-screen",
        client_id="boiser-win",
        game_title="明日方舟·卫戍协议",
        window_title="MuMu",
        overlay_enabled=False,
        hotkeys_enabled=False,
    )

    game_win = WindowSnapshot(
        hwnd=42,
        title="明日方舟 - MuMu模拟器12",
        process_name="MuMuPlayer.exe",
        rect=WindowRect(0, 0, 1280, 720),
        is_foreground=True,
    )
    wechat_win = WindowSnapshot(
        hwnd=99,
        title="微信",
        process_name="WeChat.exe",
        rect=WindowRect(50, 50, 900, 600),
        is_foreground=True,
    )
    backend = _FakeCaptureBackend(
        [game_win],
        [_make_img((20, 30, 40)), _make_img((240, 220, 50))],
    )
    now_box = [1000.0]

    ready_ev = asyncio.Event()

    async def on_ready(frame: dict[str, Any]) -> None:
        commentaries.append(frame)
        ready_ev.set()

    ws_client = ScreenWsClient(
        cfg,
        connect_factory=connect_factory,
        on_commentary_ready=on_ready,
    )
    runner = ScreenWatchRunner(
        cfg,
        backend=backend,
        ws_client=ws_client,
        overlay=DesktopSubtitleOverlay(enabled=False),
        target_window=game_win,
        clock=lambda: now_box[0],
    )

    try:
        assert await check_ws_or_start(ws_client, cfg) is True
        assert seen_headers[0]["Authorization"] == f"Bearer {token}"
        assert seen_headers[0]["X-Screen-Adapter"] == "win-screen"
        assert seen_headers[0]["X-Screen-Client-Id"] == "boiser-win"

        # Tick 1: initial sync (0 Token)
        st1 = await runner.step_once()
        assert st1 == "pushed:initial_sync"
        assert sw.status_summary()["buffered_frames"] == 1

        # Tick 2: big highlight after cooldown -> triggers standalone commentary
        sw._last_commentary_at = 0.0
        now_box[0] = 1005.0
        st2 = await runner.step_once()
        assert st2 == "pushed:highlight_delta"
        await asyncio.wait_for(ready_ev.wait(), timeout=3.0)
        assert commentaries[0]["text"] == "哇这波大招开得太极限了喵!"

        # Tick 3: user switches to WeChat -> auto watch.pause wipes server RAM frames
        backend._fg = wechat_win
        now_box[0] = 1006.0
        st3 = await runner.step_once()
        assert st3.startswith("paused:sensitive_foreground:")
        assert sw.status_summary()["paused"] is True
        assert sw.status_summary()["buffered_frames"] == 0

        # Tick 4: back to game -> auto watch.resume
        backend._fg = game_win
        now_box[0] = 1007.0
        st4 = await runner.step_once()
        assert st4 == "pushed:initial_sync"
        assert sw.status_summary()["paused"] is False

        # Ping RTT check
        rtt = await ws_client.ping(timeout=2.0)
        assert rtt >= 0.0
        await ws_client.stop_watch(timeout=2.0)
        assert sw.status_summary()["buffered_frames"] == 0
    finally:
        await ws_client.close()
        await pair.close()
        await asyncio.gather(server_task, return_exceptions=True)
        await sw.close()
        await store.close()


async def check_ws_or_start(ws_client: ScreenWsClient, cfg: ScreenClientConfig) -> bool:
    await ws_client.connect()
    ready = await ws_client.start_watch(game_title=cfg.game_title, window_title=cfg.window_title)
    return ready.get("type") == "watch.ready"


@pytest.mark.asyncio
async def test_check_ws_and_window_matching(capsys: pytest.CaptureFixture[str]) -> None:
    game = WindowSnapshot(
        hwnd=11,
        title="明日方舟 - MuMu模拟器12",
        process_name="MuMuPlayer.exe",
        rect=WindowRect(0, 0, 1280, 720),
    )
    term = WindowSnapshot(
        hwnd=12,
        title="Windows PowerShell",
        process_name="pwsh.exe",
        rect=WindowRect(0, 0, 900, 500),
    )
    assert match_window([term, game], "mumu") == game
    assert match_window([term, game], "11") == game
    assert match_window([term, game], "mumu", exclude_hwnds=frozenset({11})) is None

    backend = _FakeCaptureBackend([game, term], [_make_img((0, 0, 0))])
    assert run_list_windows(backend) == 0
    out = capsys.readouterr().out
    assert "MuMuPlayer.exe" in out
    assert "明日方舟" in out

    # Also verify check_ws against scripted fake WS
    class ScriptedWs:
        def __init__(self) -> None:
            self.q: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            if msg["type"] == "watch.start":
                await self.q.put(
                    json.dumps(
                        {
                            "type": "watch.ready",
                            "paused": False,
                            "config": {"frame_ttl_seconds": 15, "min_pulse_interval_seconds": 25},
                        }
                    )
                )
            elif msg["type"] == "ping":
                await self.q.put(json.dumps({"type": "pong", "ts": 1.0}))
            elif msg["type"] == "watch.stop":
                await self.q.put(json.dumps({"type": "watch.stopped", "cleared": 0}))

        async def recv(self) -> str:
            return await self.q.get()

        async def close(self) -> None:
            pass

    async def factory(url: str, *, additional_headers: dict[str, str]) -> Any:
        _ = url, additional_headers
        return ScriptedWs()

    cfg = ScreenClientConfig(
        ws_url="ws://192.168.50.116:12149/ws/screen/fake",
        ws_token="t" * 40,
    )
    assert await check_ws(cfg, connect_factory=factory) == 0
    assert "看屏通道握手正常" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_windows_sounddevice_mic_player_and_lan_proxy_bypass() -> None:
    # 1. LAN/Mesh IP always bypasses proxy even when system proxies are configured
    assert _resolve_ws_proxy("ws://192.168.50.116:12149/ws/voice/secret") is None
    assert _resolve_ws_proxy("ws://100.64.0.1:12149/ws/voice/secret") is None
    assert _resolve_ws_proxy("ws://127.0.0.1:12145/ws/voice/secret") is None

    # 2. Fake PortAudio / sounddevice module
    written_chunks: list[bytes] = []
    aborted_flags: list[bool] = []

    class FakeInputStream:
        def __init__(self, *, callback: Any, **kwargs: Any) -> None:
            self.callback = callback
            self.kwargs = kwargs
            self.started = False
            self.closed = False

        def start(self) -> None:
            self.started = True
            self.callback(b"\x01\x02" * 480, 480, None, None)

        def stop(self) -> None:
            self.started = False

        def close(self) -> None:
            self.closed = True

    class FakeOutputStream:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def start(self) -> None:
            pass

        def write(self, data: bytes) -> None:
            written_chunks.append(bytes(data))

        def stop(self) -> None:
            pass

        def abort(self) -> None:
            aborted_flags.append(True)

        def close(self) -> None:
            pass

    class FakeSd:
        class default:
            device = (1, 2)

        RawInputStream = FakeInputStream
        RawOutputStream = FakeOutputStream

        @staticmethod
        def query_devices() -> list[dict[str, Any]]:
            return [
                {"name": "Speakers", "max_input_channels": 0},
                {"name": "HyperX SoloCast", "max_input_channels": 1},
            ]

    backend_name, devs = list_audio_devices(platform_name="win32", sd_module=FakeSd)
    assert backend_name == "PortAudio/WASAPI"
    assert devs == [("1", "HyperX SoloCast [默认]")]

    mic = create_mic_capture(
        device="default",
        sample_rate=16000,
        frame_bytes=960,
        platform_name="win32",
        sd_module=FakeSd,
    )
    assert isinstance(mic, SoundDeviceMicCapture)
    await mic.start()
    frame = await asyncio.wait_for(mic.read_frame(), timeout=2.0)
    assert len(frame) == 960
    await mic.stop()

    player = RawStreamAudioPlayer(
        enable_streaming=True,
        prefer_sounddevice=True,
        sd_module=FakeSd,
    )
    await player.start()
    try:
        player.begin_stream("turn-win-1", seq=1, fmt="pcm_48k_stereo")
        # Deliberately split across 4-byte stereo frame boundary to test alignment buffering
        player.push_chunk("turn-win-1", b"\x10\x20\x30")
        player.push_chunk("turn-win-1", b"\x40\x50\x60\x70\x80")
        player.end_stream("turn-win-1", seq=1)
        await asyncio.wait_for(player.wait_idle(), timeout=3.0)
        assert b"".join(written_chunks) == b"\x10\x20\x30\x40\x50\x60\x70\x80"
        cur = player.playback_cursor("turn-win-1")
        assert cur["completed_seq"] == 1
    finally:
        await player.stop()


@pytest.mark.asyncio
async def test_voice_gateway_relays_turn_start_kind() -> None:
    from voice_gateway.config import VoiceGatewayConfig
    from voice_gateway.session import VoiceGatewaySession

    sent: list[dict[str, Any]] = []

    async def send_text(raw: str) -> None:
        sent.append(json.loads(raw))

    async def send_bytes(data: bytes) -> None:
        _ = data

    cfg = VoiceGatewayConfig(
        gateway_token="g" * 40,
        ws_url="ws://127.0.0.1:12141/ws/companion/test",
        ws_token="c" * 40,
    )
    session = VoiceGatewaySession(
        config=cfg,
        send_text=send_text,
        send_bytes=send_bytes,
        stt_provider=object(),
        tts_provider=object(),
    )
    await session._on_upstream_turn_start({"turn_id": "sw-1", "kind": "screen_pulse"})
    await session._on_upstream_turn_start({"turn_id": "sp-2"})
    assert sent[0] == {"type": "turn.start", "turn_id": "sw-1", "kind": "screen_pulse"}
    assert sent[1] == {"type": "turn.start", "turn_id": "sp-2"}
