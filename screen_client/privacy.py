"""Fail-closed privacy guard for Windows window-scoped screen watching."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

DEFAULT_PRIVACY_KEYWORDS: tuple[str, ...] = (
    # Password managers & secret tools
    "vaultwarden",
    "bitwarden",
    "1password",
    "keepass",
    "lastpass",
    "dashlane",
    "enpass",
    "password",
    "credential",
    "密码",
    "密钥",
    "验证码",
    # Private chat & personal messaging
    "wechat",
    "weixin",
    "微信",
    "tim.exe",
    "qq.exe",
    "qqnt",
    "telegram",
    "discord",
    "whatsapp",
    "signal",
    "feishu",
    "lark",
    "dingtalk",
    "钉钉",
    # Banking, payment, private browsing & security prompts
    "alipay",
    "支付宝",
    "网银",
    "银行",
    "支付",
    "付款",
    "收银台",
    "inprivate",
    "incognito",
    "无痕",
    "隐私窗口",
    "安全验证",
    "login",
    "sign in",
    "登录",
    # System / admin / credential screens
    "taskmgr",
    "任务管理器",
    "控制面板",
    "windows 安全",
    "credentialui",
    "hakimi-admin",
    "管理后台",
)


@dataclass(frozen=True)
class WindowRect:
    """Screen-space rectangle for a desktop window."""

    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)


@dataclass(frozen=True)
class WindowSnapshot:
    """Metadata snapshot of one Windows desktop window."""

    hwnd: int
    title: str
    process_name: str
    rect: WindowRect
    is_minimized: bool = False
    is_foreground: bool = False


@dataclass(frozen=True)
class PrivacyDecision:
    """Result of evaluating whether the current frame may be captured and pushed."""

    allowed: bool
    should_pause: bool
    reason: str = ""


def rect_overlap_ratio(target: WindowRect, blocker: WindowRect) -> float:
    """Compute fraction of target's area covered by blocker in [0.0, 1.0]."""
    if target.area <= 0 or blocker.area <= 0:
        return 0.0
    ix1 = max(target.left, blocker.left)
    iy1 = max(target.top, blocker.top)
    ix2 = min(target.right, blocker.right)
    iy2 = min(target.bottom, blocker.bottom)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    return min(1.0, inter / float(target.area))


class PrivacyGuard:
    """Evaluates target & foreground windows fail-closed before every capture tick."""

    def __init__(
        self,
        *,
        extra_blacklist: Iterable[str] = (),
        occlusion_threshold: float = 0.15,
    ) -> None:
        merged = list(DEFAULT_PRIVACY_KEYWORDS)
        for item in extra_blacklist:
            clean = str(item or "").strip().lower()
            if clean and clean not in merged:
                merged.append(clean)
        self._keywords: tuple[str, ...] = tuple(merged)
        self._occlusion_threshold = max(0.01, min(0.95, float(occlusion_threshold)))

    def match_sensitive(self, title: str, process_name: str = "") -> str | None:
        """Return the matched sensitive keyword if title or process is blacklisted."""
        haystack = f"{title} {process_name}".lower()
        for kw in self._keywords:
            if kw in haystack:
                return kw
        return None

    def evaluate(
        self,
        target: WindowSnapshot | None,
        foreground: WindowSnapshot | None,
        *,
        manual_paused: bool = False,
        pause_on_unfocused: bool = False,
        monitor_mode: bool = False,
        ignored_hwnds: frozenset[int] = frozenset(),
    ) -> PrivacyDecision:
        """Return whether capturing a frame now is safe or must trigger watch.pause."""
        if manual_paused:
            return PrivacyDecision(allowed=False, should_pause=True, reason="manual_pause")

        if foreground is not None and foreground.hwnd not in ignored_hwnds:
            hit = self.match_sensitive(foreground.title, foreground.process_name)
            if hit is not None:
                return PrivacyDecision(
                    allowed=False,
                    should_pause=True,
                    reason=f"sensitive_foreground:{hit}",
                )

        if monitor_mode:
            return PrivacyDecision(allowed=True, should_pause=False)

        if target is None:
            return PrivacyDecision(allowed=False, should_pause=True, reason="target_window_missing")

        if target.is_minimized or target.rect.width < 120 or target.rect.height < 120:
            return PrivacyDecision(
                allowed=False, should_pause=True, reason="target_window_minimized"
            )

        target_hit = self.match_sensitive(target.title, target.process_name)
        if target_hit is not None:
            return PrivacyDecision(
                allowed=False,
                should_pause=True,
                reason=f"sensitive_target:{target_hit}",
            )

        if (
            foreground is not None
            and foreground.hwnd != target.hwnd
            and foreground.hwnd not in ignored_hwnds
        ):
            if pause_on_unfocused:
                return PrivacyDecision(
                    allowed=False,
                    should_pause=True,
                    reason="target_unfocused",
                )
            # Screen-space capture (mss) reads composited desktop pixels over target.rect,
            # so if another window overlaps the game region, pause to avoid leaking it.
            overlap = rect_overlap_ratio(target.rect, foreground.rect)
            if overlap >= self._occlusion_threshold:
                return PrivacyDecision(
                    allowed=False,
                    should_pause=True,
                    reason="target_occluded",
                )

        return PrivacyDecision(allowed=True, should_pause=False)
