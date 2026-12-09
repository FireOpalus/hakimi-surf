"""Configuration loader and secret sanitization for the Windows screen_client."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from voice_client.config import load_dotenv_file

DEFAULT_SCREEN_ENV_FILE = Path.home() / ".config/hakimi-screen/.env"

_ADAPTER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_WS_SECRET_PATH_RE = re.compile(r"(/ws/(?:screen|voice|companion))/[A-Za-z0-9_-]{12,}")

OverlayPosition = Literal["bottom_right", "top_right", "top_left", "bottom_left"]
_VALID_OVERLAY_POSITIONS: frozenset[str] = frozenset(
    {"bottom_right", "top_right", "top_left", "bottom_left"}
)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _parse_float(raw: str | None, default: float, name: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} 必须是数字: {raw!r}") from exc


def _parse_int(raw: str | None, default: int, name: str) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数: {raw!r}") from exc


def _parse_bool(raw: str | None, default: bool, name: str) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} 必须是布尔值 (true/false): {raw!r}")


def _non_empty(merged: Mapping[str, str], key: str, default: str = "") -> str:
    raw = merged.get(key)
    if raw is None:
        return default
    stripped = raw.strip()
    return stripped if stripped else default


def _parse_csv_tuple(raw: str) -> tuple[str, ...]:
    if not raw.strip():
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def is_lan_or_private_ws_url(url: str) -> bool:
    """Return True when url points to localhost, RFC1918 LAN, or CGNAT/Tailscale Mesh."""
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host in {"localhost", "dx4600", "dx4600.local"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip in _TAILSCALE_V6_NET:
        return True
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def sanitize_screen_text(text: str, config: ScreenClientConfig | None = None) -> str:
    """Redact screen WS tokens and secret path segments from logs and errors."""
    out = _WS_SECRET_PATH_RE.sub(r"\1/<SECRET>", str(text or ""))
    if config is not None:
        tok = config.ws_token.strip()
        if tok:
            out = out.replace(tok, "<REDACTED>")
        for raw_url in (config.ws_url, config.fallback_ws_url):
            clean_url = raw_url.strip()
            if clean_url:
                masked_url = _WS_SECRET_PATH_RE.sub(r"\1/<SECRET>", clean_url)
                if masked_url != clean_url:
                    out = out.replace(clean_url, masked_url)
    return out


@dataclass(frozen=True)
class ScreenClientConfig:
    """Immutable configuration for the Windows screen-watch companion client."""

    ws_url: str = ""
    fallback_ws_url: str = ""
    ws_token: str = ""
    adapter_id: str = "win-screen"
    client_id: str = "boiser-win"

    game_title: str = ""
    window_title: str = ""
    monitor_index: int = 0

    sample_interval_sec: float = 1.0
    heartbeat_push_sec: float = 4.5
    idle_keepalive_sec: float = 11.0
    change_threshold: float = 0.26
    idle_threshold: float = 0.025
    max_edge: int = 1024
    jpeg_quality: int = 78

    pause_on_unfocused: bool = False
    privacy_blacklist: tuple[str, ...] = ()

    overlay_enabled: bool = True
    overlay_duration_sec: float = 7.5
    overlay_position: OverlayPosition = "bottom_right"
    hotkeys_enabled: bool = True

    ping_interval_sec: float = 20.0
    voice_env_file: str = ""

    def candidate_urls(self) -> list[str]:
        """Return ordered deduplicated WS URLs (primary LAN first, optional fallback second)."""
        urls: list[str] = []
        for raw in (self.ws_url, self.fallback_ws_url):
            clean = raw.strip()
            if clean and clean not in urls:
                urls.append(clean)
        return urls

    def require_ws(self) -> None:
        """Validate WebSocket URL(s) and Bearer token without revealing secrets."""
        urls = self.candidate_urls()
        if not urls:
            raise ValueError(
                f"缺少 SCREEN_WS_URL：请在 {DEFAULT_SCREEN_ENV_FILE} 或环境变量中配置看屏 WS 地址。"
            )
        for url in urls:
            if not (url.startswith("ws://") or url.startswith("wss://")):
                raise ValueError("SCREEN_WS_URL 格式无效：必须以 ws:// 或 wss:// 开头。")
        token = self.ws_token.strip()
        if not token:
            raise ValueError(
                f"缺少 SCREEN_WS_TOKEN：请在 {DEFAULT_SCREEN_ENV_FILE} 或环境变量中配置鉴权 Token。"
            )
        if len(token) < 32:
            raise ValueError("SCREEN_WS_TOKEN 长度不能少于 32 字符。")


def load_screen_config(
    *,
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> ScreenClientConfig:
    """Load ScreenClientConfig from dotenv + environment variables (env wins)."""
    path = env_file if env_file is not None else DEFAULT_SCREEN_ENV_FILE
    merged: dict[str, str] = {}
    merged.update(load_dotenv_file(path))
    source_env = os.environ if environ is None else environ
    for key, val in source_env.items():
        if val is not None:
            merged[key] = val

    adapter_id = _non_empty(merged, "SCREEN_ADAPTER_ID", "win-screen")
    if not _ADAPTER_ID_RE.fullmatch(adapter_id):
        raise ValueError(f"SCREEN_ADAPTER_ID 格式无效 (需小写字母开头，2-32位): {adapter_id!r}")

    client_id = _non_empty(merged, "SCREEN_CLIENT_ID", "boiser-win")
    if not _CLIENT_ID_RE.fullmatch(client_id):
        raise ValueError(f"SCREEN_CLIENT_ID 格式无效 (1-64位字母数字._-): {client_id!r}")

    pos_raw = _non_empty(merged, "SCREEN_OVERLAY_POSITION", "bottom_right").lower()
    if pos_raw not in _VALID_OVERLAY_POSITIONS:
        raise ValueError(f"SCREEN_OVERLAY_POSITION 无效: {pos_raw!r}")
    overlay_position: OverlayPosition = pos_raw  # type: ignore[assignment]

    return ScreenClientConfig(
        ws_url=_non_empty(merged, "SCREEN_WS_URL", ""),
        fallback_ws_url=_non_empty(merged, "SCREEN_WS_FALLBACK_URL", ""),
        ws_token=_non_empty(merged, "SCREEN_WS_TOKEN", ""),
        adapter_id=adapter_id,
        client_id=client_id,
        game_title=_non_empty(merged, "SCREEN_GAME_TITLE", ""),
        window_title=_non_empty(merged, "SCREEN_WINDOW_TITLE", ""),
        monitor_index=max(
            0, _parse_int(merged.get("SCREEN_MONITOR_INDEX"), 0, "SCREEN_MONITOR_INDEX")
        ),
        sample_interval_sec=_clamp(
            _parse_float(
                merged.get("SCREEN_SAMPLE_INTERVAL_SEC"), 1.0, "SCREEN_SAMPLE_INTERVAL_SEC"
            ),
            0.4,
            5.0,
        ),
        heartbeat_push_sec=_clamp(
            _parse_float(merged.get("SCREEN_HEARTBEAT_PUSH_SEC"), 4.5, "SCREEN_HEARTBEAT_PUSH_SEC"),
            2.0,
            12.0,
        ),
        idle_keepalive_sec=_clamp(
            _parse_float(
                merged.get("SCREEN_IDLE_KEEPALIVE_SEC"), 11.0, "SCREEN_IDLE_KEEPALIVE_SEC"
            ),
            5.0,
            14.0,
        ),
        change_threshold=_clamp(
            _parse_float(merged.get("SCREEN_CHANGE_THRESHOLD"), 0.26, "SCREEN_CHANGE_THRESHOLD"),
            0.05,
            0.95,
        ),
        idle_threshold=_clamp(
            _parse_float(merged.get("SCREEN_IDLE_THRESHOLD"), 0.025, "SCREEN_IDLE_THRESHOLD"),
            0.002,
            0.25,
        ),
        max_edge=int(
            _clamp(
                _parse_int(merged.get("SCREEN_MAX_EDGE"), 1024, "SCREEN_MAX_EDGE"),
                320,
                1280,
            )
        ),
        jpeg_quality=int(
            _clamp(
                _parse_int(merged.get("SCREEN_JPEG_QUALITY"), 78, "SCREEN_JPEG_QUALITY"),
                45,
                95,
            )
        ),
        pause_on_unfocused=_parse_bool(
            merged.get("SCREEN_PAUSE_ON_UNFOCUSED"), False, "SCREEN_PAUSE_ON_UNFOCUSED"
        ),
        privacy_blacklist=_parse_csv_tuple(merged.get("SCREEN_PRIVACY_BLACKLIST", "")),
        overlay_enabled=_parse_bool(
            merged.get("SCREEN_OVERLAY_ENABLED"), True, "SCREEN_OVERLAY_ENABLED"
        ),
        overlay_duration_sec=_clamp(
            _parse_float(
                merged.get("SCREEN_OVERLAY_DURATION_SEC"), 7.5, "SCREEN_OVERLAY_DURATION_SEC"
            ),
            2.0,
            20.0,
        ),
        overlay_position=overlay_position,
        hotkeys_enabled=_parse_bool(
            merged.get("SCREEN_HOTKEYS_ENABLED"), True, "SCREEN_HOTKEYS_ENABLED"
        ),
        ping_interval_sec=_clamp(
            _parse_float(merged.get("SCREEN_PING_INTERVAL_SEC"), 20.0, "SCREEN_PING_INTERVAL_SEC"),
            5.0,
            120.0,
        ),
        voice_env_file=_non_empty(merged, "VOICE_ENV_FILE", ""),
    )
