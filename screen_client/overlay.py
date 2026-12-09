"""Windows non-focus-stealing click-through subtitle overlay and global hotkeys (F8/F9)."""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import queue
import sys
import threading
from collections.abc import Callable

from .config import OverlayPosition

# Windows extended styles for non-activating, click-through topmost HUD bubble
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000

_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_MOD_NOREPEAT = 0x4000
_VK_F8 = 0x77
_VK_F9 = 0x78
_HOTKEY_PAUSE_ID = 101
_HOTKEY_LOOK_ID = 102


class DesktopSubtitleOverlay:
    """Thread-safe, click-through, non-focus-stealing subtitle bubble on Windows."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        duration_sec: float = 7.5,
        position: OverlayPosition = "bottom_right",
    ) -> None:
        self.enabled = bool(enabled and sys.platform == "win32")
        self.duration_sec = max(2.0, float(duration_sec))
        self.position = position
        self._queue: queue.Queue[tuple[str, str, float] | None] = queue.Queue(maxsize=32)
        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._ready = threading.Event()
        self._closed = False

    @property
    def hwnd(self) -> int:
        """Overlay HWND so PrivacyGuard never treats our own HUD as an occluding window."""
        return self._hwnd

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._closed = False
        self._thread = threading.Thread(target=self._run_tk, name="hakimi-overlay", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.5)

    def show(self, text: str, *, tag: str = "哈基米", duration_sec: float | None = None) -> None:
        """Display one subtitle toast without stealing focus from any fullscreen/borderless game."""
        if not self.enabled or self._closed:
            return
        clean = " ".join(str(text or "").split()).strip()
        if not clean:
            return
        dur = self.duration_sec if duration_sec is None else max(1.5, float(duration_sec))
        if self._queue.full():
            with contextlib.suppress(queue.Empty):
                self._queue.get_nowait()
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait((tag, clean[:260], dur))

    def close(self) -> None:
        self._closed = True
        if self._thread is None:
            return
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)
        self._thread.join(timeout=1.5)
        self._thread = None
        self._hwnd = 0

    def _run_tk(self) -> None:  # pragma: no cover - Windows desktop UI
        try:
            import tkinter as tk
        except Exception:
            self.enabled = False
            self._ready.set()
            return

        try:
            root = tk.Tk()
        except Exception:
            self.enabled = False
            self._ready.set()
            return

        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.88)
        root.configure(bg="#1A1526")

        frame = tk.Frame(
            root,
            bg="#1A1526",
            highlightbackground="#E6A9EC",
            highlightthickness=2,
            padx=14,
            pady=10,
        )
        frame.pack(fill="both", expand=True)

        title_var = tk.StringVar(value="🐱 哈基米")
        body_var = tk.StringVar(value="")

        title_lbl = tk.Label(
            frame,
            textvariable=title_var,
            fg="#FFD670",
            bg="#1A1526",
            font=("Microsoft YaHei UI", 10, "bold"),
            anchor="w",
            justify="left",
        )
        title_lbl.pack(fill="x", anchor="w")

        body_lbl = tk.Label(
            frame,
            textvariable=body_var,
            fg="#F5F0FF",
            bg="#1A1526",
            font=("Microsoft YaHei UI", 11),
            wraplength=400,
            anchor="w",
            justify="left",
        )
        body_lbl.pack(fill="x", anchor="w", pady=(4, 0))

        root.update_idletasks()
        try:
            hwnd = int(ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id())
            self._hwnd = hwnd
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            new_style = (
                style
                | _WS_EX_LAYERED
                | _WS_EX_TRANSPARENT
                | _WS_EX_TOPMOST
                | _WS_EX_TOOLWINDOW
                | _WS_EX_NOACTIVATE
            )
            user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, new_style)
        except Exception:
            pass

        hide_after_id: list[str | None] = [None]

        def _place_window() -> None:
            root.update_idletasks()
            w = root.winfo_reqwidth()
            h = root.winfo_reqheight()
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            margin_x = 28
            margin_y = 64
            if self.position == "top_right":
                x, y = max(0, sw - w - margin_x), margin_y
            elif self.position == "top_left":
                x, y = margin_x, margin_y
            elif self.position == "bottom_left":
                x, y = margin_x, max(0, sh - h - margin_y)
            else:
                x, y = max(0, sw - w - margin_x), max(0, sh - h - margin_y)
            root.geometry(f"{w}x{h}+{x}+{y}")

        def _hide() -> None:
            hide_after_id[0] = None
            with contextlib.suppress(Exception):
                root.withdraw()

        def _poll() -> None:
            if self._closed:
                with contextlib.suppress(Exception):
                    root.destroy()
                return
            latest: tuple[str, str, float] | None = None
            stop_now = False
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    stop_now = True
                    break
                latest = item
            if stop_now:
                with contextlib.suppress(Exception):
                    root.destroy()
                return
            if latest is not None:
                tag, text, dur = latest
                title_var.set(f"🐱 {tag}")
                body_var.set(text)
                _place_window()
                root.deiconify()
                root.attributes("-topmost", True)
                if hide_after_id[0] is not None:
                    with contextlib.suppress(Exception):
                        root.after_cancel(hide_after_id[0])
                hide_after_id[0] = root.after(int(dur * 1000), _hide)
            root.after(80, _poll)

        self._ready.set()
        root.after(80, _poll)
        with contextlib.suppress(Exception):
            root.mainloop()


class WinGlobalHotkeys:
    """Optional Windows global hotkeys (F8=privacy pause toggle, F9=look now)."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        on_toggle_pause: Callable[[], None] | None = None,
        on_look_now: Callable[[], None] | None = None,
    ) -> None:
        self.enabled = bool(enabled and sys.platform == "win32")
        self._on_toggle_pause = on_toggle_pause
        self._on_look_now = on_look_now
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._ready = threading.Event()
        self.registered_pause = False
        self.registered_look = False

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_loop, name="hakimi-hotkeys", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.5)

    def stop(self) -> None:
        tid = self._thread_id
        if tid and sys.platform == "win32":  # pragma: no cover - Windows only
            with contextlib.suppress(Exception):
                ctypes.windll.user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
            self._thread_id = 0

    def _run_loop(self) -> None:  # pragma: no cover - Windows message pump
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = int(kernel32.GetCurrentThreadId())
        try:
            self.registered_pause = bool(
                user32.RegisterHotKey(None, _HOTKEY_PAUSE_ID, _MOD_NOREPEAT, _VK_F8)
            )
            self.registered_look = bool(
                user32.RegisterHotKey(None, _HOTKEY_LOOK_ID, _MOD_NOREPEAT, _VK_F9)
            )
            self._ready.set()
            if not (self.registered_pause or self.registered_look):
                return
            msg = ctypes.wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == _WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    if hk_id == _HOTKEY_PAUSE_ID and self._on_toggle_pause is not None:
                        with contextlib.suppress(Exception):
                            self._on_toggle_pause()
                    elif hk_id == _HOTKEY_LOOK_ID and self._on_look_now is not None:
                        with contextlib.suppress(Exception):
                            self._on_look_now()
        finally:
            if self.registered_pause:
                with contextlib.suppress(Exception):
                    user32.UnregisterHotKey(None, _HOTKEY_PAUSE_ID)
            if self.registered_look:
                with contextlib.suppress(Exception):
                    user32.UnregisterHotKey(None, _HOTKEY_LOOK_ID)
            self._ready.set()
