"""CLI and all-in-one Windows game-streaming + voice companion runner."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import os
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .capture import CaptureBackend, CaptureError, create_capture_backend, match_window
from .config import (
    DEFAULT_SCREEN_ENV_FILE,
    ScreenClientConfig,
    load_screen_config,
    sanitize_screen_text,
)
from .diff_engine import FrameDiffEngine
from .overlay import DesktopSubtitleOverlay, WinGlobalHotkeys
from .privacy import PrivacyGuard, WindowSnapshot
from .ws_client import ScreenWsClient, ScreenWsError


def _safe_endpoint_label(ws_url: str) -> str:
    if not ws_url:
        return "(custom)"
    parsed = urlparse(ws_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return "(configured)"


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for `python -m screen_client`."""
    parser = argparse.ArgumentParser(
        prog="hakimi-screen",
        description="哈基米 Windows 游戏伴看推屏 + 同机语音陪玩客户端 (/ws/screen + /ws/voice)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=f"看屏 .env 配置路径 (默认: {DEFAULT_SCREEN_ENV_FILE})",
    )
    parser.add_argument(
        "--voice-env-file",
        type=Path,
        default=None,
        help="配合 --with-voice 使用的语音 .env 配置路径 (默认: ~/.config/hakimi-voice/.env)",
    )
    parser.add_argument(
        "--window",
        default=None,
        help="要直播给哈基米看的窗口标题关键字、进程名或 HWND 编号",
    )
    parser.add_argument(
        "--monitor",
        type=int,
        default=None,
        help="显式抓取整块显示器（1 起算）；不传时默认仅抓选定窗口",
    )
    parser.add_argument(
        "--game",
        default=None,
        help="当前游玩的游戏名称（同步告知看屏与语音主脑）",
    )
    parser.add_argument(
        "--with-voice",
        action="store_true",
        help="同机一键联动 voice_client 开启语音连麦陪玩（推荐）",
    )
    parser.add_argument(
        "--voice-mode",
        choices=("vad", "ptt"),
        default=None,
        help="配合 --with-voice 覆盖拾音模式: vad 或 ptt",
    )
    parser.add_argument(
        "--voice-device",
        default=None,
        help="配合 --with-voice 覆盖麦克风设备编号或名称",
    )
    parser.add_argument(
        "--no-overlay",
        action="store_true",
        help="关闭桌面免抢焦点悬浮字幕气泡",
    )
    parser.add_argument(
        "--no-hotkeys",
        action="store_true",
        help="关闭 Windows 全局热键 (F8 隐私暂停 / F9 看这波)",
    )
    parser.add_argument(
        "--pause-on-unfocused",
        action="store_true",
        help="严格隐私模式：目标游戏窗口失去焦点时立刻暂停推屏",
    )

    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--list-windows",
        action="store_true",
        help="列出当前可见窗口（供选择 --window）并退出",
    )
    group.add_argument(
        "--check-ws",
        action="store_true",
        help="测试 /ws/screen 鉴权握手与 ping RTT 后退出（零 Token 消耗）",
    )
    return parser


def run_list_windows(backend: CaptureBackend | None = None) -> int:
    """List visible desktop windows so the user can choose a target window."""
    cap = backend or create_capture_backend()
    owns_cap = backend is None
    try:
        windows = cap.list_windows()
        if not windows:
            print("未检测到可见桌面窗口。")
            return 0
        print("当前可见窗口:")
        for idx, win in enumerate(windows, start=1):
            flags: list[str] = []
            if win.is_foreground:
                flags.append("前台")
            if win.is_minimized:
                flags.append("最小化")
            flag_str = f" ({'/'.join(flags)})" if flags else ""
            proc = win.process_name or "-"
            print(
                f"  [{idx:2d}] {win.rect.width}x{win.rect.height:<5d} "
                f"{proc:<22.22s} | {win.title}{flag_str}  (hwnd={win.hwnd})"
            )
        return 0
    finally:
        if owns_cap:
            cap.close()


async def check_ws(
    config: ScreenClientConfig,
    *,
    connect_factory: Any = None,
) -> int:
    """Verify /ws/screen handshake, server config, and ping RTT (0 LLM tokens)."""
    if connect_factory is None:
        config.require_ws()
    client = ScreenWsClient(config, connect_factory=connect_factory)
    chosen = await client.connect()
    try:
        ready = await client.start_watch(
            game_title=config.game_title or "连通性自检",
            window_title=config.window_title or "self-check",
        )
        rtt_ms = await client.ping(timeout=10.0)
        await client.stop_watch(timeout=5.0)
        cfg = ready.get("config") if isinstance(ready.get("config"), dict) else {}
        ttl = cfg.get("frame_ttl_seconds", "-")
        interval = cfg.get("min_pulse_interval_seconds", "-")
        proactive = cfg.get("proactive_commentary_enabled", "-")
        print(
            f"✅ 看屏通道握手正常: endpoint={_safe_endpoint_label(chosen)} "
            f"rtt={rtt_ms:.1f}ms (ttl={ttl}s, min_pulse={interval}s, proactive={proactive})"
        )
        return 0
    finally:
        await client.close()


def _select_window_interactive(
    backend: CaptureBackend,
    query: str,
    *,
    exclude_hwnds: frozenset[int] = frozenset(),
) -> tuple[WindowSnapshot | None, int]:
    """Resolve target window from query or interactive prompt. Returns (window, monitor_index)."""
    windows = backend.list_windows()
    if query:
        matched = match_window(windows, query, exclude_hwnds=exclude_hwnds)
        if matched is not None:
            return matched, 0
        print(f"⚠️ 未直接找到匹配 {query!r} 的窗口，请从下方列表选择：")

    selectable = [w for w in windows if w.hwnd not in exclude_hwnds]
    if not selectable:
        raise CaptureError("当前未找到可抓取的桌面窗口，请先打开游戏窗口后再启动。")

    is_tty = False
    with contextlib.suppress(Exception):
        is_tty = os.isatty(sys.stdin.fileno())
    if not is_tty:
        raise CaptureError(
            f"未找到匹配 {query!r} 的窗口，且当前为非交互终端；"
            "请先运行 --list-windows 并指定 --window。"
        )

    print("请选择要直播给哈基米看的窗口（输入编号，或输入 m1 抓 1 号显示器，留空取消）：")
    for idx, win in enumerate(selectable, start=1):
        proc = win.process_name or "-"
        status = " [最小化]" if win.is_minimized else ""
        print(
            f"  [{idx:2d}] {win.rect.width}x{win.rect.height:<5d} "
            f"{proc:<20.20s} | {win.title}{status}"
        )
    raw = input("选择序号 > ").strip()
    if not raw:
        raise CaptureError("已取消选窗。")
    if raw.lower().startswith("m") and raw[1:].isdigit():
        return None, max(1, int(raw[1:]))
    if raw.isdigit():
        pick = int(raw)
        if 1 <= pick <= len(selectable):
            return selectable[pick - 1], 0
    matched = match_window(selectable, raw)
    if matched is not None:
        return matched, 0
    raise CaptureError(f"无效选择: {raw!r}")


class ScreenWatchRunner:
    """Coordinates capture, privacy guard, 0-Token diff engine, overlay, and /ws/screen."""

    def __init__(
        self,
        config: ScreenClientConfig,
        *,
        backend: CaptureBackend,
        ws_client: ScreenWsClient | None = None,
        overlay: DesktopSubtitleOverlay | None = None,
        target_window: WindowSnapshot | None = None,
        monitor_index: int = 0,
        connect_factory: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.backend = backend
        self.clock = clock
        self.monitor_index = max(0, int(monitor_index))
        self.target_hwnd: int = target_window.hwnd if target_window is not None else 0
        self.target_title: str = (
            target_window.title
            if target_window is not None
            else (
                f"Monitor #{self.monitor_index}" if self.monitor_index > 0 else config.window_title
            )
        )
        self.game_title: str = config.game_title or self.target_title

        self.overlay = (
            overlay
            if overlay is not None
            else DesktopSubtitleOverlay(
                enabled=config.overlay_enabled,
                duration_sec=config.overlay_duration_sec,
                position=config.overlay_position,
            )
        )
        self.privacy = PrivacyGuard(extra_blacklist=config.privacy_blacklist)
        self.diff = FrameDiffEngine(
            heartbeat_push_sec=config.heartbeat_push_sec,
            idle_keepalive_sec=config.idle_keepalive_sec,
            change_threshold=config.change_threshold,
            idle_threshold=config.idle_threshold,
            max_edge=config.max_edge,
            jpeg_quality=config.jpeg_quality,
        )

        self._manual_paused = False
        self._remote_paused = False
        self._last_pause_reason = ""
        self._look_requested = asyncio.Event()
        self._disconnected = asyncio.Event()
        self._frames_pushed = 0
        self._commentaries_requested = 0

        self.ws = (
            ws_client
            if ws_client is not None
            else ScreenWsClient(
                config,
                connect_factory=connect_factory,
                on_commentary_ready=self._on_commentary_ready,
                on_commentary_result=self._on_commentary_result,
                on_config_sync=self._on_config_sync,
                on_error=self._on_error,
                on_disconnect=self._on_disconnect,
            )
        )

    @property
    def manual_paused(self) -> bool:
        return self._manual_paused

    @property
    def frames_pushed(self) -> int:
        return self._frames_pushed

    def _ignored_hwnds(self) -> frozenset[int]:
        hwnds: set[int] = set()
        if self.overlay.hwnd:
            hwnds.add(self.overlay.hwnd)
        console_getter = getattr(self.backend, "get_console_hwnd", None)
        if callable(console_getter):
            ch = int(console_getter() or 0)
            if ch:
                hwnds.add(ch)
        return frozenset(hwnds)

    def toggle_manual_pause(self) -> bool:
        """Toggle manual boss-key privacy pause (never auto-resumed while active)."""
        self._manual_paused = not self._manual_paused
        if self._manual_paused:
            self.diff.reset()
            print(
                "🔒 [看屏] 已手动开启隐私暂停（将清空服务端内存缓存，再按 [p]/F8 恢复）",
                flush=True,
            )
            self.overlay.show(
                "已隐私暂停（本地与服务端画面已清空）", tag="看屏护卫", duration_sec=3.0
            )
        else:
            print("▶️ [看屏] 已恢复画面伴看", flush=True)
            self.overlay.show("已恢复画面伴看~", tag="看屏护卫", duration_sec=2.5)
        return self._manual_paused

    def request_look_now(self) -> None:
        """Request an immediate dual-frame commentary pulse on the next tick."""
        if self._manual_paused:
            print("ℹ️ [看屏] 当前处于隐私暂停状态，请先恢复后再触发「看这波」。", flush=True)
            return
        self._look_requested.set()
        print("👀 [看屏] 已呼唤哈基米看一眼当前画面...", flush=True)

    def show_voice_subtitle(self, kind: str, text: str) -> None:
        """Mirror voice_client replies into the click-through game overlay."""
        tag = "哈基米 · 看屏吐槽" if kind == "screen_pulse" else "哈基米"
        self.overlay.show(text, tag=tag)

    async def _on_commentary_ready(self, frame: dict[str, Any]) -> None:
        text = str(frame.get("text") or "").strip()
        if not text:
            return
        delivered_qq = bool(frame.get("delivered_qq"))
        suffix = " (已同步QQ)" if delivered_qq else ""
        print(f"📺 哈基米(看屏){suffix}: {text}", flush=True)
        self.overlay.show(text, tag="哈基米 · 看屏吐槽")

    async def _on_commentary_result(self, frame: dict[str, Any]) -> None:
        status = str(frame.get("status") or "").strip()
        reason = str(frame.get("reason") or "").strip()
        if status == "error":
            print(f"⚠️ [看屏] 吐槽请求异常: {reason or 'unknown'}", flush=True)

    async def _on_config_sync(self, frame: dict[str, Any]) -> None:
        cfg = frame.get("config")
        if isinstance(cfg, dict) and not cfg.get("enabled", True):
            self.diff.reset()
            print("ℹ️ [看屏] 服务端管理台已关闭屏幕伴看，等待重新开启。", flush=True)

    async def _on_error(self, frame: dict[str, Any]) -> None:
        reason = sanitize_screen_text(str(frame.get("reason") or "unknown"), self.config)
        print(f"⚠️ [看屏] 服务端错误: {reason}", flush=True)

    async def _on_disconnect(self) -> None:
        self._disconnected.set()

    async def step_once(self) -> str:
        """Execute one capture -> privacy -> diff -> WS push tick. Returns status code."""
        force_look = self._look_requested.is_set()
        if force_look:
            self._look_requested.clear()

        monitor_mode = self.monitor_index > 0
        fg = await asyncio.to_thread(self.backend.get_foreground_window)
        target: WindowSnapshot | None = None
        if not monitor_mode:
            target = (
                await asyncio.to_thread(self.backend.refresh_window, self.target_hwnd)
                if self.target_hwnd
                else None
            )
            if target is None and self.config.window_title:
                windows = await asyncio.to_thread(self.backend.list_windows)
                target = match_window(
                    windows, self.config.window_title, exclude_hwnds=self._ignored_hwnds()
                )
                if target is not None:
                    self.target_hwnd = target.hwnd
                    self.target_title = target.title

        decision = self.privacy.evaluate(
            target,
            fg,
            manual_paused=self._manual_paused,
            pause_on_unfocused=self.config.pause_on_unfocused,
            monitor_mode=monitor_mode,
            ignored_hwnds=self._ignored_hwnds(),
        )
        if not decision.allowed:
            self.diff.reset()
            if decision.should_pause and not self._remote_paused and self.ws.connected:
                with contextlib.suppress(Exception):
                    await self.ws.pause_watch(timeout=3.0)
                self._remote_paused = True
                if decision.reason != self._last_pause_reason:
                    self._last_pause_reason = decision.reason
                    if decision.reason != "manual_pause":
                        print(
                            f"🔒 [隐私护卫] 已自动暂停推屏并清缓存 ({decision.reason})",
                            flush=True,
                        )
            return f"paused:{decision.reason}"

        if self._remote_paused and self.ws.connected:
            with contextlib.suppress(Exception):
                await self.ws.resume_watch(timeout=3.0)
            self._remote_paused = False
            if self._last_pause_reason and self._last_pause_reason != "manual_pause":
                print("▶️ [隐私护卫] 画面安全，已自动恢复看屏", flush=True)
            self._last_pause_reason = ""

        try:
            if monitor_mode:
                img = await asyncio.to_thread(self.backend.capture_monitor, self.monitor_index)
            else:
                assert target is not None
                self.target_title = target.title
                img = await asyncio.to_thread(self.backend.capture_rect, target.rect)
        except CaptureError as exc:
            log_msg = sanitize_screen_text(str(exc), self.config)
            if self._last_pause_reason != log_msg:
                self._last_pause_reason = log_msg
                print(f"⚠️ [看屏] 抓帧跳过: {log_msg}", flush=True)
            return "capture_error"

        push = await asyncio.to_thread(
            self.diff.ingest,
            img,
            now=self.clock(),
            force_commentary=force_look,
        )
        if push is None:
            return "skipped_idle"

        ack = await self.ws.push_frames(
            push.frames_b64,
            request_commentary=push.request_commentary,
            change_score=push.change_score,
            captured_at=push.captured_at,
            game_title=self.game_title,
            window_title=self.target_title,
        )
        accepted = int(ack.get("accepted") or 0)
        if accepted > 0:
            self._frames_pushed += accepted
            if push.request_commentary:
                self._commentaries_requested += 1
        return f"pushed:{push.trigger_reason}"

    async def run(self, stop_event: asyncio.Event) -> None:
        """Run the watch loop with automatic reconnect until stop_event is set."""
        loop = asyncio.get_running_loop()
        self.overlay.start()
        hotkeys = WinGlobalHotkeys(
            enabled=self.config.hotkeys_enabled,
            on_toggle_pause=lambda: loop.call_soon_threadsafe(self.toggle_manual_pause),
            on_look_now=lambda: loop.call_soon_threadsafe(self.request_look_now),
        )
        hotkeys.start()
        backoff = 1.0
        try:
            while not stop_event.is_set():
                self._disconnected.clear()
                try:
                    chosen = await self.ws.connect()
                    ready = await self.ws.start_watch(
                        game_title=self.game_title,
                        window_title=self.target_title,
                    )
                    self._remote_paused = bool(ready.get("paused", False))
                    backoff = 1.0
                    hk_note = (
                        " | 全局热键: F8暂停 / F9看这波"
                        if (hotkeys.registered_pause or hotkeys.registered_look)
                        else ""
                    )
                    print(
                        f"📺 看屏推流已上线 ({_safe_endpoint_label(chosen)}) | "
                        f"目标: {self.target_title} | 游戏: {self.game_title}{hk_note}",
                        flush=True,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    detail = sanitize_screen_text(str(exc), self.config)
                    print(f"⚠️ [看屏] 连接失败，{backoff:.0f}s 后重试: {detail}", flush=True)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                    backoff = min(15.0, backoff * 1.8)
                    continue

                while not stop_event.is_set() and not self._disconnected.is_set():
                    t0 = time.monotonic()
                    try:
                        await self.step_once()
                    except asyncio.CancelledError:
                        raise
                    except ScreenWsError as exc:
                        detail = sanitize_screen_text(str(exc), self.config)
                        print(f"⚠️ [看屏] 通道中断，准备重连: {detail}", flush=True)
                        break
                    except Exception as exc:
                        print(
                            f"⚠️ [看屏] 采样异常: {sanitize_screen_text(str(exc), self.config)}",
                            flush=True,
                        )
                    elapsed = time.monotonic() - t0
                    wait_s = max(0.05, self.config.sample_interval_sec - elapsed)
                    # Wake immediately on stop_event, disconnect, or manual "look now" trigger.
                    wait_tasks = [
                        asyncio.create_task(stop_event.wait()),
                        asyncio.create_task(self._disconnected.wait()),
                        asyncio.create_task(self._look_requested.wait()),
                    ]
                    try:
                        await asyncio.wait(
                            wait_tasks, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED
                        )
                    finally:
                        for wt in wait_tasks:
                            if not wt.done():
                                wt.cancel()
                        await asyncio.gather(*wait_tasks, return_exceptions=True)

                if not stop_event.is_set():
                    with contextlib.suppress(Exception):
                        await self.ws.close()
                    self.diff.reset()
                    print("🔄 [看屏] 正在重新连接 DX4600...", flush=True)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=1.5)
        finally:
            hotkeys.stop()
            self.diff.reset()
            with contextlib.suppress(Exception):
                if self.ws.connected:
                    await self.ws.stop_watch(timeout=3.0)
            with contextlib.suppress(Exception):
                await self.ws.close()
            self.overlay.close()


async def _run_screen_only_console(runner: ScreenWatchRunner, stop_event: asyncio.Event) -> None:
    """Minimal console key handler for standalone screen-watch mode (without --with-voice)."""
    print("=" * 64)
    print("操作说明 (纯看屏模式):")
    print("  [p] / F8  隐私暂停/恢复（立即清空本地与服务端画面缓存）")
    print("  [c] / F9  呼唤哈基米立刻「看这波」（双帧因果吐槽）")
    print("  [q]       优雅退出并关闭推屏")
    print("=" * 64, flush=True)

    is_tty = False
    with contextlib.suppress(Exception):
        is_tty = os.isatty(sys.stdin.fileno())

    if sys.platform == "win32" and is_tty:  # pragma: no cover - Windows console
        import msvcrt

        while not stop_event.is_set():
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                if ch in ("q", "Q", "\x03", "\x04"):
                    stop_event.set()
                    return
                if ch in ("p", "P"):
                    runner.toggle_manual_pause()
                elif ch in ("c", "C"):
                    runner.request_look_now()
            await asyncio.sleep(0.05)
        return

    while not stop_event.is_set():
        line = await asyncio.to_thread(sys.stdin.readline)
        if line == "":
            stop_event.set()
            return
        cmd = line.strip().lower()
        if cmd in ("q", "quit", "exit"):
            stop_event.set()
            return
        if cmd in ("p", "pause"):
            runner.toggle_manual_pause()
        elif cmd in ("c", "look"):
            runner.request_look_now()


async def run_companion_session(
    config: ScreenClientConfig,
    *,
    with_voice: bool = False,
    voice_env_file: Path | None = None,
    voice_mode: str | None = None,
    voice_device: str | None = None,
    backend: CaptureBackend | None = None,
    connect_factory: Any = None,
) -> int:
    """Run standalone screen-watch or all-in-one screen + voice companion session."""
    if connect_factory is None:
        config.require_ws()

    cap = backend or create_capture_backend()
    owns_cap = backend is None
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop_event.set)
            installed_signals.append(sig)

    try:
        monitor_idx = config.monitor_index
        target_win: WindowSnapshot | None = None
        if monitor_idx <= 0:
            exclude: set[int] = set()
            cg = getattr(cap, "get_console_hwnd", None)
            if callable(cg):
                ch = int(cg() or 0)
                if ch:
                    exclude.add(ch)
            target_win, monitor_idx = _select_window_interactive(
                cap, config.window_title, exclude_hwnds=frozenset(exclude)
            )

        runner = ScreenWatchRunner(
            config,
            backend=cap,
            target_window=target_win,
            monitor_index=monitor_idx,
            connect_factory=connect_factory,
        )

        if not with_voice:
            screen_task = asyncio.create_task(runner.run(stop_event), name="screen-watch-loop")
            console_task = asyncio.create_task(
                _run_screen_only_console(runner, stop_event), name="screen-console-loop"
            )
            try:
                await stop_event.wait()
            finally:
                stop_event.set()
                for t in (console_task, screen_task):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(console_task, screen_task, return_exceptions=True)
            print("\n👋 已退出哈基米看屏伴玩客户端。", flush=True)
            return 0

        from voice_client.cli import run_interactive_session
        from voice_client.config import load_config as load_voice_config

        v_env = voice_env_file
        if v_env is None and config.voice_env_file:
            v_env = Path(config.voice_env_file)
        voice_cfg = load_voice_config(env_file=v_env)
        v_updates: dict[str, Any] = {}
        if runner.game_title:
            v_updates["game_title"] = runner.game_title
        if voice_mode is not None:
            v_updates["voice_mode"] = voice_mode
        if voice_device is not None:
            v_updates["audio_input_device"] = voice_device
        if v_updates:
            voice_cfg = dataclasses.replace(voice_cfg, **v_updates)

        def _handle_extra_key(ch: str) -> bool:
            if ch in ("p", "P"):
                runner.toggle_manual_pause()
                return True
            if ch in ("c", "C"):
                runner.request_look_now()
                return True
            return False

        screen_task = asyncio.create_task(runner.run(stop_event), name="screen-watch-loop")
        try:
            rc = await run_interactive_session(
                voice_cfg,
                external_stop_event=stop_event,
                on_assistant_text=runner.show_voice_subtitle,
                on_extra_key=_handle_extra_key,
                extra_banner_lines=(
                    "  [p] / F8 隐私暂停/恢复看屏（瞬间清空本地与服务端缓存）",
                    "  [c] / F9 呼唤哈基米立刻「看这波」（双帧因果吐槽）",
                ),
            )
            return rc
        finally:
            stop_event.set()
            if not screen_task.done():
                screen_task.cancel()
            await asyncio.gather(screen_task, return_exceptions=True)
    finally:
        for sig in installed_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
        if owns_cap:
            cap.close()


def _configure_stdio_utf8() -> None:
    """Prevent Windows cp936/gbk consoles from crashing on emoji/Unicode output."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with contextlib.suppress(Exception):
                reconf(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for `python -m screen_client`."""
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_windows:
        try:
            return run_list_windows()
        except CaptureError as exc:
            print(f"❌ 错误: {exc}", file=sys.stderr)
            return 1

    try:
        config = load_screen_config(env_file=args.env_file)
        updates: dict[str, Any] = {}
        if args.window is not None:
            updates["window_title"] = args.window
        if args.monitor is not None:
            updates["monitor_index"] = max(0, int(args.monitor))
        if args.game is not None:
            updates["game_title"] = args.game
        if args.no_overlay:
            updates["overlay_enabled"] = False
        if args.no_hotkeys:
            updates["hotkeys_enabled"] = False
        if args.pause_on_unfocused:
            updates["pause_on_unfocused"] = True
        if updates:
            config = dataclasses.replace(config, **updates)

        if args.check_ws:
            return asyncio.run(check_ws(config))

        return asyncio.run(
            run_companion_session(
                config,
                with_voice=bool(args.with_voice),
                voice_env_file=args.voice_env_file,
                voice_mode=args.voice_mode,
                voice_device=args.voice_device,
            )
        )
    except KeyboardInterrupt:
        return 0
    except (ValueError, CaptureError, ScreenWsError, RuntimeError, OSError) as exc:
        print(f"❌ 错误: {exc}", file=sys.stderr)
        return 1
