"""Typed ``RuntimeServices`` protocols and safe optional collaborator accessors.

Provides structural protocols describing the ``Service`` runtime contract and
its collaborators, together with small typed helpers that work seamlessly with
both full ``Service`` instances and partial ``SimpleNamespace`` test doubles
without scattering blind ``getattr``/``hasattr`` chains across delivery and
service lifecycle code.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from .config import Settings
from .models import Message


@runtime_checkable
class Closeable(Protocol):
    def close(self) -> Any: ...


@runtime_checkable
class Prunable(Protocol):
    def prune(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class IdentityProtocol(Protocol):
    def is_muted(self, platform: str, user_id: str) -> bool: ...
    def cached_person_id(self, platform: str, user_id: str) -> str | None: ...
    async def resolve_person_id(
        self, platform: str, user_id: str, *, create: bool = False
    ) -> str | None: ...
    async def person_mute_source(self, person_id: str) -> str | None: ...


@runtime_checkable
class WorldExperienceProtocol(Protocol):
    ready: bool

    def chatting(self) -> Any: ...
    async def spend_chat_tx(self, reply_id: str, now: float, *, message: Any = None) -> Any: ...
    async def confirmed_tx(
        self,
        message: Message,
        reply_id: str,
        now: float,
        texts: list[str],
        *,
        dedicated: str | None = None,
    ) -> Any: ...
    async def battery(self, message: Message, now: float) -> float: ...
    async def prune(self, now: float, *, confirmed_retention_days: int = 60) -> Any: ...


@runtime_checkable
class WorldStateProtocol(Protocol):
    experience: WorldExperienceProtocol

    def clock(self) -> float: ...
    def proactive_suspended(self) -> bool: ...
    async def refresh(self) -> Any: ...
    async def record_group_proactive(self, scope: str, *, now: float) -> Any: ...
    async def update_state(self, **kwargs: Any) -> Any: ...


@runtime_checkable
class VoiceReplyProtocol(Protocol):
    def allowed_for_message(self, message: Message) -> bool: ...
    def allowed_for_song(self, message: Message) -> bool: ...
    def can_send_now(
        self, scope: str, *, explicit: bool = False, is_group: bool = False
    ) -> tuple[bool, Any]: ...
    async def synthesize(self, text: str, *, output_format: str = "mp3") -> Any: ...
    def note_sent(self, scope: str) -> None: ...


@runtime_checkable
class SongLibraryProtocol(Protocol):
    titles: Sequence[str]

    async def load_for_delivery(
        self,
        title: str,
        *,
        preferred_fmt: str = "mp3",
        segment: str | None = None,
        allow_full: bool = False,
    ) -> tuple[bytes, str, str, int, str]: ...


@runtime_checkable
class ShareResonanceProtocol(Protocol):
    ready: bool

    async def on_public_experience(self, **kwargs: Any) -> Any: ...
    async def pop_due_shares(self, *, now: float, limit: int = 2) -> Sequence[Any]: ...
    async def prune(self, *, now: float) -> int: ...
    async def dismiss_group_shares_for_event(self, **kwargs: Any) -> Any: ...


@runtime_checkable
class SenderProtocol(Protocol):
    async def send(
        self,
        message: Message,
        text: str,
        proactive: bool = False,
        *,
        before_send: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class ChatModuleProtocol(Protocol):
    supports_voice: bool
    preferred_voice_format: str
    supports_sticker: bool
    supports_rich_card: bool
    supports_emoji_like: bool
    supports_typing: bool
    supports_quick_ack: bool
    supports_reply_anchor: bool

    async def send_chat(self, message: Message, text: str, **kwargs: Any) -> Any: ...


@runtime_checkable
class RuntimeServices(Protocol):
    """Core runtime surface shared by ``Service``, outbound delivery, and mixins."""

    s: Settings
    store: Any
    sessions: Any
    sender: Any
    hot: Any
    bot_guard: Any
    moderation: Any
    memes: Any
    public_memory: Any
    diary: Any
    proactive: Any
    compressor: Any
    world_state: Any
    identity: Any
    voice_reply: Any
    songs: Any
    share_resonance: Any
    plugin_bus: Any
    life_engine: Any
    secrets: Sequence[str]

    def output(self, text: str) -> str: ...
    def record(self, event: str, *, emit_audit: bool = True) -> None: ...
    async def recalled(self, members: list[Message]) -> bool: ...
    def batch_authorized(
        self,
        message: Message,
        members: list[Message],
        *,
        bypass_mute_user_id: str | None = None,
        bypass_mute_user_ids: set[str] | frozenset[str] | None = None,
    ) -> bool: ...
    async def _finish_delivery_audit(
        self, reply: dict[str, Any], status: str, detail: str = ""
    ) -> None: ...


# ---------------------------------------------------------------------------
# Typed optional collaborator helpers (safe with partial test stubs)
# ---------------------------------------------------------------------------


def opt_attr(obj: Any, name: str, default: Any = None) -> Any:
    """Safely read an optional attribute from a runtime service or test double."""
    if obj is None:
        return default
    return getattr(obj, name, default)


def has_attr(obj: Any, name: str) -> bool:
    """Safely check whether a runtime collaborator defines ``name``."""
    return obj is not None and hasattr(obj, name)


def service_sender(service: RuntimeServices | Any) -> Any:
    return opt_attr(service, "sender")


def service_identity(service: RuntimeServices | Any) -> IdentityProtocol | None:
    return opt_attr(service, "identity")


def service_world_state(service: RuntimeServices | Any) -> WorldStateProtocol | None:
    return opt_attr(service, "world_state")


def service_voice_reply(service: RuntimeServices | Any) -> VoiceReplyProtocol | None:
    return opt_attr(service, "voice_reply")


def service_songs(service: RuntimeServices | Any) -> SongLibraryProtocol | None:
    return opt_attr(service, "songs")


def service_resonance(service: RuntimeServices | Any) -> ShareResonanceProtocol | None:
    return opt_attr(service, "share_resonance")


def service_memes(service: RuntimeServices | Any) -> Any:
    return opt_attr(service, "memes")


def service_plugin_bus(service: RuntimeServices | Any) -> Any:
    return opt_attr(service, "plugin_bus")


def service_life_engine(service: RuntimeServices | Any) -> Any:
    return opt_attr(service, "life_engine")


def service_proactive(service: RuntimeServices | Any) -> Any:
    return opt_attr(service, "proactive")


def service_secrets(
    service: RuntimeServices | Any,
    fallback: Callable[[Any], Sequence[str]],
) -> Sequence[str]:
    return opt_attr(service, "secrets") or fallback(service.s)


def format_service_output(
    service: RuntimeServices | Any,
    text: str,
    *,
    apply_output: bool = True,
) -> str:
    if apply_output:
        formatter = opt_attr(service, "output")
        if callable(formatter):
            return str(formatter(text))
    return text


def world_clock(world: WorldStateProtocol | Any, default_fn: Callable[[], float]) -> float:
    clock_fn = opt_attr(world, "clock")
    return float(clock_fn()) if callable(clock_fn) else float(default_fn())


def event_field(event: Any, name: str, default: Any = None) -> Any:
    """Extract a field from either a dict event or an object event."""
    if isinstance(event, Mapping):
        return event.get(name, default)
    return opt_attr(event, name, default)


async def close_optional(obj: Any) -> None:
    """Close an optional sync or async ``Closeable`` collaborator safely."""
    if isinstance(obj, Closeable):
        result = obj.close()
        if inspect.isawaitable(result):
            await result


def clear_queue_wakeup(store: Any, attr_name: str) -> None:
    """Clear an optional ``asyncio.Event`` wakeup handle on ``store`` before claiming."""
    wakeup = opt_attr(store, attr_name)
    if wakeup is not None:
        wakeup.clear()


def signal_queue_wakeup(store: Any, attr_name: str) -> None:
    """Signal an optional ``asyncio.Event`` wakeup handle on ``store``."""
    wakeup = opt_attr(store, attr_name)
    if wakeup is not None:
        wakeup.set()


async def wait_queue_or_sleep(
    store: Any,
    wait_method: str,
    *,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    fallback_seconds: float = 0.25,
) -> None:
    """Await ``store.<wait_method>()`` when available, otherwise sleep briefly."""
    waiter = opt_attr(store, wait_method)
    if callable(waiter):
        await waiter()
    else:
        await sleep_fn(fallback_seconds)


__all__ = [
    "ChatModuleProtocol",
    "Closeable",
    "IdentityProtocol",
    "Prunable",
    "RuntimeServices",
    "SenderProtocol",
    "ShareResonanceProtocol",
    "SongLibraryProtocol",
    "VoiceReplyProtocol",
    "WorldExperienceProtocol",
    "WorldStateProtocol",
    "clear_queue_wakeup",
    "close_optional",
    "event_field",
    "format_service_output",
    "has_attr",
    "opt_attr",
    "service_identity",
    "service_life_engine",
    "service_memes",
    "service_plugin_bus",
    "service_proactive",
    "service_resonance",
    "service_secrets",
    "service_sender",
    "service_songs",
    "service_voice_reply",
    "service_world_state",
    "signal_queue_wakeup",
    "wait_queue_or_sleep",
    "world_clock",
]
