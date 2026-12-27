"""Ephemeral, scope-bound message/revocation ring. No user content is logged."""

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import chain
from weakref import WeakSet


@dataclass
class Ring:
    messages: OrderedDict = field(default_factory=OrderedDict)
    recalls: OrderedDict = field(default_factory=OrderedDict)
    sequence: int = 0
    size: int = 0


@dataclass(eq=False)
class PendingTurn:
    """Track in-flight work independently of the LRU history size."""

    scope: tuple
    sources: list
    revoked: bool = False
    on_revoke: Callable[[], object] | None = None

    def revoke(self):
        self.revoked = True
        cancel, self.on_revoke = self.on_revoke, None
        if cancel is not None:
            cancel()


class HotRing:
    def __init__(self, *, groups=64, byte_limit=8 * 1024 * 1024):
        self.groups, self.byte_limit = groups, byte_limit
        self.rings = OrderedDict()
        self._pending: WeakSet[PendingTurn] = WeakSet()

    def track_turn(self, message, sources):
        # Owner actions can add a recent upload after the initial durable check.
        turn = PendingTurn(self.key(message), sources)
        self._pending.add(turn)
        return turn

    @staticmethod
    def key(message):
        return (message.platform, message.bot_id, message.kind, message.conversation_id)

    def ring(self, message):
        key = self.key(message)
        if key not in self.rings:
            self.rings[key] = Ring()
        self.rings.move_to_end(key)
        while len(self.rings) > self.groups:
            self.rings.popitem(last=False)
        return self.rings[key]

    def observe(self, message):
        ring = self.ring(message)
        if message.event_id in ring.messages:
            return ring.sequence
        ring.sequence += 1
        size = len(message.model_dump_json().encode())
        ring.messages[message.event_id] = (ring.sequence, message, size)
        ring.size += size
        while len(ring.messages) > 200:
            _, (_, _, old_size) = ring.messages.popitem(last=False)
            ring.size -= old_size
        while sum(r.size for r in self.rings.values()) > self.byte_limit:
            oldest = next(iter(self.rings.values()))
            if oldest.messages:
                _, (_, _, old_size) = oldest.messages.popitem(last=False)
                oldest.size -= old_size
            else:
                self.rings.popitem(last=False)
        return ring.sequence

    def clear(self, message):
        self.rings.pop(self.key(message), None)

    def revoke_turns(self, message):
        key = self.key(message)
        for turn in list(self._pending):
            if turn.scope == key:
                turn.revoke()

    def lookup(self, message, event_id):
        ring = self.rings.get(self.key(message))
        if not ring or self.recalled(message, event_id):
            return None
        row = ring.messages.get(str(event_id))
        return row[1] if row else None

    def recall(self, message, event_id):
        key = self.key(message)
        for turn in list(self._pending):
            if turn.scope == key and any(
                str(event_id) == m.event_id or str(event_id) in m.quoted_event_ids
                for m in turn.sources
            ):
                turn.revoke()
        ring = self.ring(message)
        ring.recalls[str(event_id)] = time.monotonic()
        while len(ring.recalls) > 400:
            ring.recalls.popitem(last=False)

    def recalled(self, message, event_id=None):
        ring = self.rings.get(self.key(message))
        return bool(ring and str(event_id or message.event_id) in ring.recalls)

    def watermark(self, message):
        ring = self.rings.get(self.key(message))
        return ring.sequence if ring else 0

    def intervening(self, message, watermark, participants):
        ring = self.rings.get(self.key(message))
        return (
            sum(
                seq > watermark and item.user_id not in participants and item.user_id != item.bot_id
                for seq, item, _ in ring.messages.values()
            )
            if ring
            else 0
        )

    def recent_with_images(self, message, *, exclude_events=(), max_age_seconds=1800, limit=20):
        return self._recent_matching(
            message,
            matches=lambda item: item.images,
            exclude_events=exclude_events,
            max_age_seconds=max_age_seconds,
            limit=limit,
        )

    def recent_with_files(
        self, message, *, nearby=(), exclude_events=(), max_age_seconds=600, limit=10
    ):
        return self._recent_matching(
            message,
            nearby=nearby,
            matches=lambda item: item.files,
            file_lookup=True,
            exclude_events=exclude_events,
            max_age_seconds=max_age_seconds,
            limit=limit,
        )

    def recent_attachment_sources(self, message, *, max_age_seconds, limit):
        """Include refused media and unresolved references that may end a file search."""
        return self._recent_matching(
            message,
            file_lookup=True,
            matches=lambda item: (
                item.user_id == message.user_id
                and (item.files or item.images or item.audios or item.blocks_file_fallback)
            ),
            max_age_seconds=max_age_seconds,
            limit=limit,
        )

    def _recent_matching(
        self,
        message,
        *,
        matches,
        file_lookup=False,
        nearby=(),
        exclude_events=(),
        max_age_seconds=1800,
        limit=20,
    ):
        ring = self.rings.get(self.key(message))
        messages = ring.messages if ring else {}
        excluded = {str(event_id) for event_id in exclude_events}
        results = []
        # Jobs may be claimed or finish after a later upload. Platform timestamps
        # alone cannot distinguish two messages admitted in the same second.
        anchor = messages.get(message.event_id)
        # After a restart a pending job can have no live anchor. For equal
        # timestamps only the store's earlier rowids establish the ordering.
        persisted = {m.event_id for m in nearby} if file_lookup and not anchor else set()
        blocked_uploaders = set()
        # Missing rows from the persisted group window can predate a restart
        # or ring eviction. Search them behind the live tail, sharing its
        # stopping rule so the second source cannot bypass a missing file.
        older = ((0, m, 0) for m in reversed(nearby) if m.event_id not in messages)
        for seq, item, _ in chain(reversed(messages.values()), older):
            if (
                (anchor and seq > anchor[0])
                or (
                    file_lookup
                    and not anchor
                    and item.created_at == message.created_at
                    and item.event_id not in persisted
                )
                or item.user_id in blocked_uploaders
                or self.recalled(message, item.event_id)
                or item.user_id == item.bot_id
            ):
                continue
            if (
                message.created_at > 0
                and item.created_at > 0
                and not 0 <= message.created_at - item.created_at <= max_age_seconds
            ):
                continue
            if item.event_id not in excluded and matches(item):
                results.append(item)
            if len(results) >= limit:
                break
            if file_lookup and item.blocks_file_fallback:
                if item.user_id == message.user_id:
                    break
                # A group request may also refer to a different person's
                # upload. Bound that person's files, leaving others usable.
                blocked_uploaders.add(item.user_id)
        return list(reversed(results))

    def recent_group_activity(
        self,
        message,
        *,
        window_seconds: float = 1800,
        now: float | None = None,
        bot_ids: set[str] | frozenset[str] = frozenset(),
    ) -> dict:
        if message is None:
            return {"count": 0, "unique_users": 0, "user_ids": [], "messages": []}
        ring = self.rings.get(self.key(message))
        if not ring:
            return {"count": 0, "unique_users": 0, "user_ids": [], "messages": []}
        ref_now = time.time() if now is None else float(now)
        excluded_bots = bot_ids or frozenset()
        items = []
        for _, item, _ in reversed(list(ring.messages.values())):
            if (
                self.recalled(message, item.event_id)
                or item.user_id == item.bot_id
                or item.user_id in excluded_bots
                or item.created_at <= 0
                or (ref_now - item.created_at) > window_seconds
            ):
                continue
            items.append(item)
        chronological = list(reversed(items))
        uids = list(dict.fromkeys(item.user_id for item in chronological))
        return {
            "count": len(chronological),
            "unique_users": len(uids),
            "user_ids": uids,
            "messages": chronological,
        }
