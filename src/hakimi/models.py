from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

PlatformId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
MAX_REPLY_WINDOW_SECONDS = 900


@dataclass(slots=True)
class _ReplyWindow:
    message: "Message | None"
    expires: float


_OUTBOX_DEADLINE: ContextVar[_ReplyWindow | None] = ContextVar("outbox_deadline", default=None)
_DELIVERY_CHECK: ContextVar[Callable[[], bool] | None] = ContextVar("delivery_check", default=None)


@contextmanager
def delivery_guard(current: Callable[[], bool]) -> Iterator[None]:
    """Carry the synchronous check through text, audio and binary delivery helpers."""
    previous = _DELIVERY_CHECK.get()
    check: Callable[[], bool] | None = current

    def allowed() -> bool:
        return check is not None and check() and (previous is None or previous())

    token = _DELIVERY_CHECK.set(allowed)
    try:
        yield
    finally:
        # Child tasks may retain a copied context. Drop the captured turn there too.
        check = None
        _DELIVERY_CHECK.reset(token)


def delivery_allowed() -> bool:
    check = _DELIVERY_CHECK.get()
    return check is None or check()


class ImageRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    url: str = Field(default="", max_length=4096)
    # Opaque media id from an authenticated OneBot segment, never a local path.
    file: str = Field(default="", max_length=1024)
    file_size: int | None = Field(default=None, ge=0)
    sender_id: str = Field(default="", max_length=128)
    sender_nickname: str = Field(default="", max_length=80)
    origin: str = Field(default="", max_length=40)
    is_sticker: bool = False
    is_card_preview: bool = False

    @property
    def identity(self) -> str:
        return self.file or self.url


class FileRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(default="", max_length=255)
    file_id: str = Field(default="", max_length=1024)
    url: str = Field(default="", max_length=4096)
    file_size: int | None = Field(default=None, ge=0)
    busid: int | None = Field(default=None, ge=0)
    sender_id: str = Field(default="", max_length=128)
    sender_nickname: str = Field(default="", max_length=80)
    origin: str = Field(default="", max_length=40)

    @property
    def identity(self) -> str:
        return self.file_id or self.url or self.name


class AudioRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    url: str = Field(default="", max_length=4096)
    # Opaque media id from an authenticated OneBot record segment, never a local path.
    file: str = Field(default="", max_length=1024)
    file_size: int | None = Field(default=None, ge=0)
    duration: float | None = Field(default=None, ge=0)
    sender_id: str = Field(default="", max_length=128)
    sender_nickname: str = Field(default="", max_length=80)
    origin: str = Field(default="", max_length=40)

    @property
    def identity(self) -> str:
        return self.file or self.url


def is_forwarded_origin(origin: str) -> bool:
    return "转发" in origin or "作者声明" in origin or "forward" in origin.lower()


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    platform: PlatformId
    bot_id: str = Field(min_length=1, max_length=64)
    event_id: str = Field(min_length=1, max_length=256)
    user_id: str = Field(min_length=1, max_length=128)
    kind: Literal["private", "group"]
    conversation_id: str = Field(min_length=1, max_length=128)
    text: str = Field(max_length=24000)
    addressed: bool
    created_at: float
    sender_nickname: str = Field(default="", max_length=80)
    group_name: str = Field(default="", max_length=100)
    # Only the host's authenticated chat ingress can set this. It preserves
    # ordinary environment-only DM admission, never an Owner identity or grant.
    plugin_env_revision: str = Field(
        default="", max_length=64, repr=False, exclude_if=lambda v: not v
    )
    context_expanded: bool = False
    # The sender is authenticated, but the forwarded body is not their instruction.
    forwarded: bool = Field(default=False, exclude_if=lambda value: not value)
    # A direct instruction can accompany a forwarded text or quote. Keep
    # the file boundary even after expansion has consumed all forward IDs.
    contains_forward: bool = Field(default=False, exclude_if=lambda value: not value)
    # Resolver diagnostics are data in C, never bracketed prose in the chat/history body.
    context_status: list[Literal["reply_unavailable", "forward_unavailable", "truncated"]] = Field(
        default_factory=list, max_length=3
    )
    # Only direct text may invoke commands; quoted/card/forward text never can.
    command_text: str | None = Field(default=None, max_length=24000)
    # Only genuine top-level OneBot at segments; never inferred from text or forwards.
    mentioned_ids: list[str] = Field(default_factory=list, max_length=32)
    # Reply ids come only from top-level protocol segments; authors are verified locally.
    reply_ids: list[str] = Field(default_factory=list, max_length=2)
    # Additional sources of expanded text/media are used only for withdrawal checks.
    # They never confer reply attention or permission to address a message.
    context_reply_ids: list[str] | None = Field(
        default=None, max_length=6, exclude_if=lambda ids: ids is None
    )
    attention_reason: Literal[
        "", "private", "mention", "alias", "possible_alias", "bilibili", "reply", "command"
    ] = ""
    images: list[ImageRef] = Field(default_factory=list, max_length=2)
    files: list[FileRef] = Field(default_factory=list, max_length=2)
    audios: list[AudioRef] = Field(default_factory=list, max_length=64)
    forward_ids: list[str] = Field(default_factory=list, max_length=4)
    video_ids: list[str] = Field(default_factory=list, max_length=5)
    short_urls: list[str] = Field(default_factory=list, max_length=5)
    card_urls: list[str] = Field(default_factory=list, max_length=4)

    @property
    def quoted_event_ids(self) -> tuple[str, ...]:
        return (*self.reply_ids, *(self.context_reply_ids or ()))

    def _legacy_forward_marker(self, marker: str) -> bool:
        # Only generated headers are absent from the author's command text.
        return (
            self.platform == "onebot"
            and self.context_expanded
            and self.context_reply_ids is None
            and not self.contains_forward
            and self.text.count(marker) > (self.command_text or "").count(marker)
        )

    @property
    def legacy_inline_forward(self) -> bool:
        # Old OneBot parsers flattened inline nodes into the author's uploads.
        return self._legacy_forward_marker("[转发内容]")

    @property
    def legacy_forward(self) -> bool:
        # Merged forwards also block unrelated file fallback. Their separate
        # media origin still lets us recognize genuine accompanying uploads.
        return self.legacy_inline_forward or self._legacy_forward_marker("[合并转发]")

    @property
    def blocks_file_fallback(self) -> bool:
        """Never substitute an unrelated file for a forward or unresolved reference."""
        return bool(
            self.context_status
            or self.forwarded
            or self.contains_forward
            or self.legacy_forward
            or self.forward_ids
            or any(
                is_forwarded_origin(ref.origin) for ref in (*self.files, *self.images, *self.audios)
            )
        )

    @property
    def legacy_expanded_reply(self) -> bool:
        # New resolved quotes explicitly store an empty list when there are
        # no further dependencies. Older replies also lost media provenance.
        return (
            self.platform == "onebot"
            and self.context_expanded
            and bool(self.reply_ids)
            and self.context_reply_ids is None
        )

    @property
    def untracked_quote_chain(self) -> bool:
        return self.legacy_expanded_reply and self.text.count("\n[引用 ") > 1

    @contextmanager
    def outbox_deadline(self, expires: float | None) -> Iterator[None]:
        """Bind the claimed row to this delivery only, outside the input and serialized model."""
        window = _ReplyWindow(self, expires) if expires is not None else None
        token = _OUTBOX_DEADLINE.set(window)
        try:
            yield
        finally:
            # Child tasks inherit a copy of the context. Revoke their shared window too.
            if window is not None:
                window.message = None
            _OUTBOX_DEADLINE.reset(token)

    def reply_deadline(self, event_ttl_seconds: int) -> float:
        window = _OUTBOX_DEADLINE.get()
        if window is not None and window.message is self:
            return min(window.expires, self.created_at + MAX_REPLY_WINDOW_SECONDS)
        return self.created_at + event_ttl_seconds

    @property
    def has_possible_alias(self) -> bool:
        return self.kind == "group" and self.attention_reason == "possible_alias"

    @property
    def has_possible_qq_alias(self) -> bool:
        return self.platform == "onebot" and self.has_possible_alias

    @property
    def invites_group_review(self) -> bool:
        return self.addressed or self.has_possible_alias

    def session_parts(self, namespace: str) -> list[str]:
        return [namespace, self.platform, self.bot_id, self.kind, self.conversation_id]

    def scope_parts(self, namespace: str) -> list[str]:
        return [
            namespace,
            self.platform,
            self.bot_id,
            self.kind,
            self.conversation_id,
            self.user_id,
        ]

    def subject_parts(self, namespace: str) -> list[str]:
        return [namespace, self.platform, self.bot_id, self.user_id]


class Video(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    bvid: str = Field(pattern=r"^BV[1-9A-HJ-NP-Za-km-z]{10}$")
    mid: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    title: str = Field(max_length=200)
    description: str = Field(max_length=2000)
    author: str = Field(max_length=100)
    published_at: int

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}"
