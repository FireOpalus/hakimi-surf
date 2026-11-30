"""Shared container entrypoint, env bootstrap, and logging helpers for remote plugins."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import signal
from collections.abc import Callable, Mapping, Sequence
from typing import Any

DEFAULT_PLUGIN_WS_URL = "ws://127.0.0.1:12141/ws/plugin"
DEFAULT_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def configure_plugin_logging(
    *,
    default_level: str = "INFO",
    log_format: str = DEFAULT_LOG_FORMAT,
    quiet_loggers: Sequence[str] = (),
) -> None:
    """Initialize container logging and optionally suppress noisy third-party loggers."""
    logging.basicConfig(
        level=(os.getenv("LOG_LEVEL") or default_level).upper(),
        format=log_format,
    )
    for name in quiet_loggers:
        logging.getLogger(name).setLevel(logging.WARNING)


def resolve_plugin_connection_env(
    token_env: str,
    *,
    overrides: Mapping[str, Any] | None = None,
    fallback_token_env: str = "HAKIMI_PLUGIN_TOKEN",
    ws_url_env: str = "HAKIMI_PLUGIN_WS_URL",
    default_ws_url: str = DEFAULT_PLUGIN_WS_URL,
    require_token: bool = False,
) -> tuple[str, str]:
    """Resolve ``(ws_url, token)`` from environment variables and optional caller overrides.

    When ``require_token`` is False (the default), passing ``token`` inside ``overrides``
    defers empty-token validation to ``PluginRuntimeConfig``. When True, an empty effective
    token always raises ``RuntimeError``.
    """
    ws_url = os.getenv(ws_url_env) or default_ws_url
    token = (os.getenv(token_env) or os.getenv(fallback_token_env) or "").strip()

    has_token_override = False
    if overrides is not None:
        if overrides.get("ws_url"):
            ws_url = str(overrides["ws_url"])
        if "token" in overrides:
            has_token_override = True
            override_token = str(overrides["token"] or "").strip()
            if override_token:
                token = override_token
            elif not require_token:
                token = ""

    if not token and (require_token or not has_token_override):
        raise RuntimeError(f"{token_env} (or {fallback_token_env}) is required")
    return ws_url, token


def parse_positive_int_env(name: str, default: int) -> int:
    """Parse a strictly positive integer environment variable, falling back to ``default``."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def parse_positive_float_env(name: str, default: float) -> float:
    """Parse a strictly positive finite float environment variable, falling back to ``default``."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if (math.isfinite(value) and value > 0) else default


def parse_bool_env(name: str, *, default: bool = True) -> bool:
    """Parse a boolean environment variable using standard truthy/falsy string tokens."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if default:
        return norm not in {"0", "false", "no", "off"}
    return norm in {"1", "true", "yes", "on"}


async def run_plugin_main(
    factory: Callable[[], Any],
    *,
    default_log_level: str = "INFO",
    quiet_loggers: Sequence[str] = (),
    before_build: Callable[[], Any] | None = None,
) -> None:
    """Standard async CLI lifecycle for a remote Hakimi plugin container."""
    configure_plugin_logging(default_level=default_log_level, quiet_loggers=quiet_loggers)
    if before_build is not None:
        res = before_build()
        if inspect.isawaitable(res):
            await res
    plugin = factory()
    loop = asyncio.get_running_loop()

    def _handle_signal() -> None:
        asyncio.create_task(plugin.client.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except NotImplementedError:
            pass

    try:
        await plugin.client.run_forever()
    finally:
        close_fn = getattr(plugin, "close", None)
        if callable(close_fn):
            close_res = close_fn()
            if inspect.isawaitable(close_res):
                await close_res


__all__ = [
    "DEFAULT_LOG_FORMAT",
    "DEFAULT_PLUGIN_WS_URL",
    "configure_plugin_logging",
    "parse_bool_env",
    "parse_positive_float_env",
    "parse_positive_int_env",
    "resolve_plugin_connection_env",
    "run_plugin_main",
]
