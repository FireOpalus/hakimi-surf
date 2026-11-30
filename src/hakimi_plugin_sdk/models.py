"""Configuration models, framing helpers, and bounded notification queue for plugin SDK."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import re
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .protocol import BlobResult

log = logging.getLogger("hakimi_plugin_sdk")

_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}\Z")
_ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}\.[a-z][a-z0-9_]{0,30}\Z")
_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
_VALID_WINDOWS = frozenset({"any", "active", "closing"})
_DEFAULT_MAX_FRAME_BYTES = 262_144
_MAX_NOTIF_QUEUE_SIZE = 256
_CONTROL_NOTIF_KINDS = frozenset({"on_connect", "switch", "node_state"})
_UNSET: Any = object()

ThinkingLevel = Literal["low", "medium", "high", "xhigh"]
OutputCapKey = Literal[
    "chat_output_tokens",
    "owner_output_tokens",
    "summary_output_tokens",
    "diary_output_tokens",
]


class _BoundedNotifQueue:
    """Bounded FIFO notification buffer that never drops control frames."""

    def __init__(self, *, max_size: int = _MAX_NOTIF_QUEUE_SIZE, plugin_id: str = "") -> None:
        self._max_size = max(1, int(max_size))
        self._plugin_id = plugin_id
        self._items: deque[tuple[str, Any]] = deque()
        self._ready = asyncio.Event()
        self.dropped_events: int = 0

    def qsize(self) -> int:
        return len(self._items)

    def put_nowait(self, item: tuple[str, Any]) -> None:
        kind, _ = item
        if len(self._items) >= self._max_size:
            if kind not in _CONTROL_NOTIF_KINDS:
                # Evict oldest non-control event if present; otherwise drop this event.
                evicted = False
                for existing in self._items:
                    if existing[0] not in _CONTROL_NOTIF_KINDS:
                        self._items.remove(existing)
                        evicted = True
                        break
                self.dropped_events += 1
                if self.dropped_events == 1 or self.dropped_events % 64 == 0:
                    log.warning(
                        "event=plugin_notif_queue_dropped plugin=%s kind=%s dropped=%d",
                        self._plugin_id,
                        kind,
                        self.dropped_events,
                    )
                if not evicted:
                    return
            else:
                # Never drop control frames: evict oldest non-control event first,
                # or supersede an older state-bearing control frame of the same kind.
                evicted = False
                for existing in self._items:
                    if existing[0] not in _CONTROL_NOTIF_KINDS:
                        self._items.remove(existing)
                        self.dropped_events += 1
                        evicted = True
                        break
                if not evicted and kind in {"switch", "node_state"}:
                    for existing in self._items:
                        if existing[0] == kind:
                            self._items.remove(existing)
                            break
        self._items.append(item)
        self._ready.set()

    async def get(self) -> tuple[str, Any]:
        while not self._items:
            self._ready.clear()
            await self._ready.wait()
        item = self._items.popleft()
        if not self._items:
            self._ready.clear()
        return item


def _as_result_dict(res: Any) -> dict[str, Any]:
    if res is None:
        return {}
    if isinstance(res, dict):
        return res
    return {"result": res}


class PluginRpcError(Exception):
    """Constant-code RPC error propagated across the plugin bus."""

    def __init__(self, code: str, message: str = "") -> None:
        clean_code = str(code or "").strip() or "plugin_rpc_failed"
        self.code = clean_code
        self.message = str(message) if message else clean_code
        super().__init__(self.message if not message else f"{self.code}: {self.message}")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate_key")
        obj[key] = value
    return obj


def _reject_constant(token: str) -> Any:
    raise ValueError(f"invalid_json_constant:{token}")


def decode_ws_json_frame(
    raw: str | bytes, max_bytes: int = _DEFAULT_MAX_FRAME_BYTES
) -> dict[str, Any]:
    """Decode one bounded JSON object frame while rejecting duplicate keys or NaN/Infinity."""
    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            raise PluginRpcError("plugin_frame_too_large")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise PluginRpcError("plugin_invalid_json") from None
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > max_bytes:
            raise PluginRpcError("plugin_frame_too_large")
        text = raw
    else:
        raise PluginRpcError("plugin_invalid_json")

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (ValueError, TypeError, RecursionError):
        raise PluginRpcError("plugin_invalid_json") from None
    if not isinstance(parsed, dict):
        raise PluginRpcError("plugin_invalid_json")
    return parsed


def compute_backoff_step(
    delay: float,
    *,
    max_delay: float,
    min_delay: float = 0.01,
    rng: random.Random | None = None,
) -> tuple[float, float]:
    """Return ``(sleep_seconds, next_delay)`` for exponential backoff with half-full jitter."""
    ceiling = max(float(max_delay), float(min_delay))
    bounded = min(max(float(delay), float(min_delay)), ceiling)
    sampler = rng if rng is not None else random
    sleep_for = sampler.uniform(bounded / 2.0, bounded)
    next_delay = min(bounded * 2.0, ceiling)
    return sleep_for, next_delay


def _extract_close_code(exc: BaseException | None, ws: Any = None) -> int | None:
    if exc is not None:
        rcvd = getattr(exc, "rcvd", None)
        rcvd_code = getattr(rcvd, "code", None)
        if isinstance(rcvd_code, int):
            return rcvd_code
        exc_code = getattr(exc, "code", None)
        if isinstance(exc_code, int):
            return exc_code
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
        if status_code == 403:
            return 1008
    if ws is not None:
        ws_code = getattr(ws, "close_code", None)
        if isinstance(ws_code, int):
            return ws_code
        rcvd = getattr(ws, "close_rcvd", None)
        rcvd_code = getattr(rcvd, "code", None)
        if isinstance(rcvd_code, int):
            return rcvd_code
    return None


async def _invoke_callback(fn: Callable[..., Any], *args: Any) -> Any:
    sig = inspect.signature(fn)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs:
        res = fn(*args)
    else:
        res = fn(*args[: len(positional)])
    if inspect.isawaitable(res):
        return await res
    return res


class PluginRuntimeConfig(BaseModel):
    """Runtime connection, identity, capability, and timing configuration for a remote plugin."""

    ws_url: str
    plugin_id: str
    token: str = Field(repr=False, min_length=1)
    display_name: str = Field(min_length=1, max_length=80)
    description: str = ""
    scopes: tuple[str, ...] = ()
    node_region: Literal["KR", "CN"] = "KR"
    admin_panel: str | None = None
    attention_level: Literal["LOW", "MEDIUM", "HIGH"] = "LOW"
    capabilities: tuple[str, ...] = ()
    event_subscriptions: tuple[str, ...] = ()
    chat_platforms: tuple[str, ...] = ()
    voice_format: str | None = None
    session_exit_action: str | None = None
    reconnect_min: float = Field(default=1.0, gt=0.0)
    reconnect_max: float = Field(default=30.0, gt=0.0)
    heartbeat_seconds: float = Field(default=20.0, gt=0.0)
    rpc_timeout: float = Field(default=15.0, gt=0.0)

    @field_validator("ws_url")
    @classmethod
    def _validate_ws_url(cls, value: str) -> str:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in ("ws", "wss") or not parsed.netloc:
            raise ValueError("ws_url must be a valid ws:// or wss:// URL")
        if parsed.query:
            raise ValueError("ws_url must not contain query parameters")
        return value.strip()

    @field_validator("plugin_id")
    @classmethod
    def _validate_plugin_id(cls, value: str) -> str:
        if not _PLUGIN_ID_RE.fullmatch(value):
            raise ValueError("invalid plugin_id")
        return value

    @field_validator("session_exit_action")
    @classmethod
    def _validate_session_exit_action(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if not _ACTION_NAME_RE.fullmatch(value):
            raise ValueError("invalid session_exit_action")
        return value

    @field_validator("voice_format")
    @classmethod
    def _validate_voice_format(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if value not in {"ogg_opus", "mp3", "wav"}:
            raise ValueError("invalid voice_format")
        return value


class ThinkingSceneSpec(BaseModel):
    """Remote thinking scene declaration sent in ``plugin.hello``."""

    key: str = Field(min_length=2, max_length=64)
    label: str = Field(min_length=1, max_length=80)
    default: ThinkingLevel = "medium"
    levels: tuple[ThinkingLevel, ...] = ("low", "medium", "high", "xhigh")
    output_tokens: int = Field(default=2048, ge=128, le=16384)
    output_cap: OutputCapKey | None = None

    @field_validator("levels")
    @classmethod
    def _validate_levels(cls, value: tuple[ThinkingLevel, ...]) -> tuple[ThinkingLevel, ...]:
        if not value or len(value) > 4 or len(set(value)) != len(value):
            raise ValueError("invalid thinking levels")
        return value

    def model_post_init(self, __context: Any) -> None:
        if self.default not in self.levels:
            raise ValueError("default level must be present in levels")

    def to_hello_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "default": self.default,
            "levels": list(self.levels),
            "output_tokens": self.output_tokens,
        }
        if self.output_cap is not None:
            data["output_cap"] = self.output_cap
        return data


class ActionSpec(BaseModel):
    """Remote action declaration and handler bound to a ``HakimiPluginClient``.

    The ``handler`` receives the full ``action.run`` params dict
    (``{"action", "arguments", "origin", "target_scope", "now"}``).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    description: str = Field(min_length=1, max_length=240)
    arguments: dict[str, Any] = Field(default_factory=dict)
    origins: list[str] = Field(default_factory=lambda: ["planner"])
    effortful: bool = False
    interrupts_focus: bool = False
    window: str = "any"
    social: bool = False
    owner_only: bool = False
    aliases: list[list[Any]] = Field(default_factory=list)
    budget_lane: Literal["patrol", "proactive"] | None = None
    quotas: list[dict[str, str]] | None = None
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=1800.0)
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | BlobResult]]

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _ACTION_NAME_RE.fullmatch(value):
            raise ValueError("invalid action name")
        return value

    @field_validator("window")
    @classmethod
    def _validate_window(cls, value: str) -> str:
        if value not in _VALID_WINDOWS:
            raise ValueError("invalid action window")
        return value

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def _reject_bool_timeout(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("timeout_seconds must not be a boolean")
        return value

    def to_hello_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "arguments": self.arguments,
            "origins": list(self.origins),
            "effortful": self.effortful,
            "interrupts_focus": self.interrupts_focus,
            "window": self.window,
            "social": self.social,
            "owner_only": self.owner_only,
            "aliases": [list(alias) for alias in self.aliases],
        }
        if self.budget_lane is not None:
            data["budget_lane"] = self.budget_lane
        if self.quotas is not None:
            data["quotas"] = [dict(item) for item in self.quotas]
        if self.timeout_seconds is not None:
            data["timeout_seconds"] = self.timeout_seconds
        return data
