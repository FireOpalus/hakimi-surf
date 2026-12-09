"""Windows DPI-aware window enumeration and fast RAM-only capture via ctypes + mss."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import sys
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image

from .privacy import WindowRect, WindowSnapshot

_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_MIN_WINDOW_EDGE = 160


class CaptureError(RuntimeError):
    """Raised when window discovery or screen frame capture fails."""


class CaptureBackend(ABC):
    """Abstract desktop window discovery and image capture interface."""

    @abstractmethod
    def list_windows(self) -> list[WindowSnapshot]:
        """List visible non-trivial desktop windows."""

    @abstractmethod
    def get_foreground_window(self) -> WindowSnapshot | None:
        """Return the currently active foreground window snapshot, if any."""

    @abstractmethod
    def refresh_window(self, hwnd: int) -> WindowSnapshot | None:
        """Return up-to-date metadata for a previously selected window handle."""

    @abstractmethod
    def capture_rect(self, rect: WindowRect) -> Image.Image:
        """Capture screen region defined by rect into an in-memory RGB PIL Image."""

    @abstractmethod
    def capture_monitor(self, monitor_index: int = 1) -> Image.Image:
        """Capture an entire monitor (1-based index for mss) into an RGB PIL Image."""

    def close(self) -> None:  # noqa: B027
        """Release any backend capture resources."""


def match_window(
    windows: Sequence[WindowSnapshot],
    query: str,
    *,
    exclude_hwnds: frozenset[int] = frozenset(),
) -> WindowSnapshot | None:
    """Match a window by exact handle, title substring, or process name substring."""
    clean = query.strip()
    if not clean:
        return None
    candidates = [w for w in windows if w.hwnd not in exclude_hwnds]
    if clean.isdigit():
        target_hwnd = int(clean)
        for win in candidates:
            if win.hwnd == target_hwnd:
                return win
    lowered = clean.lower()
    # Prefer title matches over process-only matches; prefer larger (game) windows.
    title_hits = [w for w in candidates if lowered in w.title.lower()]
    if title_hits:
        title_hits.sort(key=lambda w: (w.is_foreground, w.rect.area), reverse=True)
        return title_hits[0]
    proc_hits = [w for w in candidates if lowered in w.process_name.lower()]
    if proc_hits:
        proc_hits.sort(key=lambda w: (w.is_foreground, w.rect.area), reverse=True)
        return proc_hits[0]
    return None


def _enable_win32_dpi_awareness() -> None:  # pragma: no cover - Windows only
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class Win32CaptureBackend(CaptureBackend):  # pragma: no cover - Windows runtime backend
    """Windows native ctypes + mss capture backend (no pywin32 required)."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise CaptureError("Win32CaptureBackend 仅支持 Windows 系统。")
        _enable_win32_dpi_awareness()
        try:
            import mss  # type: ignore[import-not-found]
        except ImportError as exc:
            raise CaptureError("缺少 mss 依赖，请执行: uv pip install mss") from exc
        self._mss_mod = mss
        self._sct: Any = None
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._dwmapi = getattr(ctypes.windll, "dwmapi", None)

    def _get_sct(self) -> Any:
        if self._sct is None:
            self._sct = self._mss_mod.mss()
        return self._sct

    def _get_window_title(self, hwnd: int) -> str:
        length = int(self._user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()

    def _get_process_name(self, hwnd: int) -> str:
        pid = ctypes.wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        handle = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return ""
        try:
            size = ctypes.wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(size.value)
            if self._kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name
            return ""
        finally:
            self._kernel32.CloseHandle(handle)

    def _get_window_rect(self, hwnd: int) -> WindowRect:
        rect = ctypes.wintypes.RECT()
        got = False
        if self._dwmapi is not None:
            try:
                hr = self._dwmapi.DwmGetWindowAttribute(
                    ctypes.wintypes.HWND(hwnd),
                    ctypes.wintypes.DWORD(_DWMWA_EXTENDED_FRAME_BOUNDS),
                    ctypes.byref(rect),
                    ctypes.sizeof(rect),
                )
                got = hr == 0
            except Exception:
                got = False
        if not got:
            if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return WindowRect(0, 0, 0, 0)
        return WindowRect(
            left=int(rect.left),
            top=int(rect.top),
            width=max(0, int(rect.right - rect.left)),
            height=max(0, int(rect.bottom - rect.top)),
        )

    def _snapshot_hwnd(self, hwnd: int, fg_hwnd: int) -> WindowSnapshot | None:
        if not hwnd or not self._user32.IsWindow(hwnd):
            return None
        if not self._user32.IsWindowVisible(hwnd):
            return None
        title = self._get_window_title(hwnd)
        if not title:
            return None
        minimized = bool(self._user32.IsIconic(hwnd))
        rect = self._get_window_rect(hwnd)
        proc = self._get_process_name(hwnd)
        return WindowSnapshot(
            hwnd=int(hwnd),
            title=title,
            process_name=proc,
            rect=rect,
            is_minimized=minimized,
            is_foreground=(int(hwnd) == int(fg_hwnd)),
        )

    def get_console_hwnd(self) -> int:
        """Return current console window handle (0 when detached/Windows Terminal)."""
        try:
            return int(self._kernel32.GetConsoleWindow() or 0)
        except Exception:
            return 0

    def list_windows(self) -> list[WindowSnapshot]:
        fg = int(self._user32.GetForegroundWindow() or 0)
        results: list[WindowSnapshot] = []
        own_pid = os.getpid()

        @ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
        def _enum_cb(hwnd: int, lparam: int) -> bool:
            _ = lparam
            snap = self._snapshot_hwnd(int(hwnd), fg)
            if snap is None:
                return True
            if snap.rect.width < _MIN_WINDOW_EDGE or snap.rect.height < _MIN_WINDOW_EDGE:
                if not snap.is_minimized:
                    return True
            pid = ctypes.wintypes.DWORD(0)
            self._user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
            if pid.value == own_pid and "hakimi" in snap.title.lower():
                return True
            results.append(snap)
            return True

        self._user32.EnumWindows(_enum_cb, 0)
        results.sort(key=lambda w: (not w.is_minimized, w.rect.area), reverse=True)
        return results

    def get_foreground_window(self) -> WindowSnapshot | None:
        fg = int(self._user32.GetForegroundWindow() or 0)
        if not fg:
            return None
        return self._snapshot_hwnd(fg, fg)

    def refresh_window(self, hwnd: int) -> WindowSnapshot | None:
        fg = int(self._user32.GetForegroundWindow() or 0)
        return self._snapshot_hwnd(hwnd, fg)

    def capture_rect(self, rect: WindowRect) -> Image.Image:
        if rect.width <= 0 or rect.height <= 0:
            raise CaptureError("目标窗口尺寸无效，无法截屏。")
        sct = self._get_sct()
        virtual = sct.monitors[0]
        v_left = int(virtual["left"])
        v_top = int(virtual["top"])
        v_right = v_left + int(virtual["width"])
        v_bottom = v_top + int(virtual["height"])

        left = max(v_left, rect.left)
        top = max(v_top, rect.top)
        right = min(v_right, rect.right)
        bottom = min(v_bottom, rect.bottom)
        if right <= left or bottom <= top:
            raise CaptureError("目标窗口位于可见屏幕范围之外。")
        shot = sct.grab(
            {
                "left": left,
                "top": top,
                "width": right - left,
                "height": bottom - top,
            }
        )
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def capture_monitor(self, monitor_index: int = 1) -> Image.Image:
        sct = self._get_sct()
        monitors = sct.monitors
        if monitor_index < 1 or monitor_index >= len(monitors):
            raise CaptureError(
                f"显示器编号 {monitor_index} 无效（可用范围 1..{max(1, len(monitors) - 1)}）。"
            )
        shot = sct.grab(monitors[monitor_index])
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def close(self) -> None:
        sct = self._sct
        self._sct = None
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass


def create_capture_backend() -> CaptureBackend:
    """Create the platform capture backend (Windows native)."""
    if sys.platform == "win32":
        return Win32CaptureBackend()
    raise CaptureError("当前 screen_client 抓取后端仅面向 Windows PC 运行。")
