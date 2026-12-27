"""Expand admitted OneBot references before journaling, without crossing conversation scopes."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Literal

from .models import Message
from .rich_message_parser import FORWARDED_MEDIA_ORIGIN, RichMessage, parse_forward, parse_message
from .security import Rejected, clean_text

Lookup = Callable[[Message, str], Awaitable[Message | dict | None]]
MAX_EXPANDED_CHARS = 24000
log = logging.getLogger("hakimi")


def nickname(value) -> str:
    return re.sub(r"[\r\n\[\]]", " ", clean_text(str(value or "群友")))[:80]


def sender_id(value) -> str:
    value = str(value or "")
    return value if re.fullmatch(r"[1-9][0-9]{0,19}", value) else ""


def direct_quote_content(
    source: Message, *, status: Literal["reply_unavailable", "truncated"]
) -> Message:
    """Keep only the live author's own part of a cached OneBot expansion."""
    # The resolver appends quotes before forwards. Merged links have no author
    # metadata, so they cannot be separated like the tagged media below.
    direct = source.text.partition("\n[引用 ")[0].partition("\n[转发记录 - ")[0]

    def own(refs):
        return [ref for ref in refs if ref.origin == "当前消息" and ref.sender_id == source.user_id]

    return source.model_copy(
        update={
            "text": direct,
            "images": own(source.images),
            "files": own(source.files),
            "audios": own(source.audios),
            "video_ids": [],
            "short_urls": [],
            "card_urls": [],
            "forward_ids": [],
            "reply_ids": [],
            "context_reply_ids": None,
            "context_status": sorted({*source.context_status, status}),
        }
    )


def _annotate_media(refs, source: Message, *, quoted: bool = False):
    """Attribute only the author's own media. Never promote forwarded or quoted sources."""
    name = nickname(source.sender_nickname) if quoted else source.sender_nickname
    result = []
    ambiguous = quoted and source.legacy_inline_forward
    for ref in refs:
        if ambiguous:
            result.append(
                ref.model_copy(
                    update={
                        "sender_id": "",
                        "sender_nickname": "",
                        "origin": FORWARDED_MEDIA_ORIGIN,
                    }
                )
            )
            continue
        if ref.origin == FORWARDED_MEDIA_ORIGIN:
            result.append(ref)
            continue
        if (
            quoted
            and source.context_expanded
            and ref.origin not in {"当前消息", "分享卡片封面", "当前消息·分享卡片封面"}
        ):
            if not ref.origin or (source.legacy_expanded_reply and "引用" in ref.origin):
                # Old aggregates could attribute a forward to the person who
                # quoted it. Do not let another quote make that claim trusted.
                ref = ref.model_copy(
                    update={"sender_id": "", "sender_nickname": "", "origin": "引用消息"}
                )
            result.append(ref)
            continue
        origin = "引用消息" if quoted else "当前消息"
        if getattr(ref, "is_card_preview", False):
            origin = "引用消息·分享卡片封面" if quoted else "分享卡片封面"
        result.append(
            ref.model_copy(
                update={"sender_id": source.user_id, "sender_nickname": name, "origin": origin}
            )
        )
    return result


class MessageContextResolver:
    def __init__(
        self,
        settings,
        transport,
        lookup: Lookup | None = None,
        *,
        recalled: Callable[[list[Message]], Awaitable[bool]] | None = None,
    ):
        self.s, self.transport, self.lookup = settings, transport, lookup
        self.recalled = recalled

    async def _rpc(self, action, params):
        if self.transport is None:
            raise Rejected("onebot_disconnected")
        async with asyncio.timeout(8):
            return await self.transport.call(action, params)

    def _same_scope(self, current: Message, found: Message) -> bool:
        return current.session_parts(self.s.namespace) == found.session_parts(self.s.namespace)

    def _remote_message(self, current, ref, value):
        if not isinstance(value, dict):
            raise Rejected("reply_invalid_response")
        # An adapter must supply a real peer/type: a message id alone grants no cross-chat access.
        if str(value.get("message_id", "")) != ref:
            raise Rejected("reply_scope_mismatch")
        kind = value.get("message_type")
        sender = value.get("sender") or {}
        if not isinstance(sender, dict):
            raise Rejected("reply_invalid_response")
        uid = sender_id(sender.get("user_id", value.get("user_id")))
        if kind != current.kind or not uid:
            raise Rejected("reply_scope_mismatch")
        if current.kind == "group":
            if str(value.get("group_id", "")) != current.conversation_id:
                raise Rejected("reply_scope_mismatch")
        elif uid != current.conversation_id:
            # A bot-authored private message additionally needs the real destination.
            target = str(value.get("target_id", value.get("peer_id", "")))
            if uid != current.bot_id or target != current.conversation_id:
                raise Rejected("reply_scope_mismatch")
        rich = parse_message(value.get("message", []), current.bot_id, max_chars=5000)
        if not rich.text:
            raise Rejected("reply_empty")
        name = nickname(sender.get("card") or sender.get("nickname"))
        return current.model_copy(
            update={
                "event_id": ref,
                "user_id": uid,
                "sender_nickname": name,
                "text": rich.text,
                "command_text": "",
                "reply_ids": rich.reply_ids,
                "context_status": ["truncated"] if rich.truncated else [],
                "images": rich.images,
                "files": rich.files,
                "audios": rich.audios,
                "video_ids": rich.video_ids,
                "short_urls": rich.short_urls,
                "card_urls": rich.card_urls,
                "forward_ids": rich.forward_ids,
                "contains_forward": rich.has_forward,
            }
        )

    async def _reply(self, message, ref):
        found = await self.lookup(message, ref) if self.lookup is not None else None
        if isinstance(found, Message):
            if found.event_id != ref or not self._same_scope(message, found):
                raise Rejected("reply_scope_mismatch")
            return found
        if found is None:
            found = await self._rpc("get_msg", {"message_id": int(ref)})
        if self.recalled and await self.recalled([message.model_copy(update={"event_id": ref})]):
            raise Rejected("recalled_message")
        return self._remote_message(message, ref, found)

    async def resolve(self, message: Message) -> Message:
        if message.platform != "onebot" or message.context_expanded:
            return message
        text = message.text
        statuses = set(message.context_status)
        contains_forward = message.contains_forward or bool(message.forward_ids)
        images = _annotate_media(message.images, message)
        files = _annotate_media(message.files, message)
        audios = _annotate_media(message.audios, message)
        videos, shorts, card_urls, forwards = (
            list(message.video_ids),
            list(message.short_urls),
            list(message.card_urls),
            [],
        )

        def append_text(block):
            nonlocal text
            available = MAX_EXPANDED_CHARS - len(text) - 1
            if len(block) > max(0, available):
                statuses.add("truncated")
            if available > 0:
                text += "\n" + block[:available]

        def merge(rich):
            for target, values, cap, key in (
                (images, rich.images, 2, lambda x: x.identity),
                (files, rich.files, 2, lambda x: x.identity),
                (audios, rich.audios, 64, lambda x: x.identity),
                (videos, rich.video_ids, 5, lambda x: x),
                (shorts, rich.short_urls, 5, lambda x: x),
                (card_urls, rich.card_urls, 4, lambda x: x),
            ):
                for value in values:
                    if len(target) < cap and key(value) not in [key(old) for old in target]:
                        target.append(value)

        pending = [(ref, 0) for ref in message.reply_ids[:2]]
        seen = set()
        sources = set(message.reply_ids)
        for ref, depth in pending:
            if ref in seen:
                continue
            if len(seen) >= 6:
                statuses.add("truncated")
                break
            seen.add(ref)
            try:
                original = await self._reply(message, ref)
                # Cached messages already contain their expanded chain. Copy
                # its provenance without appending the same quotes again.
                inherited = original.quoted_event_ids if original.context_expanded else ()
                if ref not in sources and len(sources) >= 6:
                    statuses.add("truncated")
                    continue
                sources.add(ref)
                overflow = len(sources.union(inherited)) > 6
                if not original.context_expanded or overflow:
                    if depth < 5:
                        pending.extend((nested, depth + 1) for nested in original.reply_ids[:2])
                    elif any(nested not in seen for nested in original.reply_ids):
                        statuses.add("truncated")
                name = nickname(original.sender_nickname)
                author = (
                    "我自己(吉米奈喵)"
                    if original.user_id == message.bot_id
                    else f"{name}(QQ:{original.user_id})"
                )
                if overflow:
                    # Traverse nearer ancestors separately, without importing
                    # the seventh source through a cached attachment.
                    original = direct_quote_content(original, status="truncated")
                else:
                    sources.update(inherited)
                statuses.update(original.context_status)
                contains_forward |= (
                    original.forwarded
                    or original.contains_forward
                    or original.legacy_forward
                    or bool(original.forward_ids)
                )
                append_text(f'[引用 {author} 的消息: "{original.text}"]')
                merge(
                    RichMessage(
                        images=_annotate_media(original.images, original, quoted=True),
                        files=_annotate_media(original.files, original, quoted=True),
                        audios=_annotate_media(original.audios, original, quoted=True),
                        video_ids=original.video_ids,
                        short_urls=original.short_urls,
                        card_urls=original.card_urls,
                    )
                )
                forwards.extend(original.forward_ids)
            except (Rejected, TimeoutError, OSError, ValueError, TypeError):
                log.warning("event=message_context_unavailable kind=reply")
                statuses.add("reply_unavailable")
        forwards = list(dict.fromkeys([*message.forward_ids, *forwards]))
        if len(forwards) > 4:
            statuses.add("truncated")
        for ref in forwards[:4]:
            try:
                value = await self._rpc("get_forward_msg", {"id": ref})
                rich = parse_forward(value, message.bot_id, include_authors=True)
                if not rich.text:
                    raise Rejected("forward_empty")
                if rich.truncated:
                    statuses.add("truncated")
                append_text(rich.text)
                merge(rich)
            except (Rejected, TimeoutError, OSError, ValueError, TypeError):
                log.warning("event=message_context_unavailable kind=forward")
                statuses.add("forward_unavailable")
        return message.model_copy(
            update={
                "text": text,
                "images": images[:2],
                "files": files[:2],
                "audios": audios[:64],
                "video_ids": videos[:5],
                "short_urls": shorts[:5],
                "card_urls": card_urls[:4],
                "forward_ids": [],
                "contains_forward": contains_forward,
                "context_expanded": True,
                "context_reply_ids": sorted(sources.difference(message.reply_ids))
                if message.reply_ids
                else None,
                "context_status": sorted(statuses),
            }
        )
