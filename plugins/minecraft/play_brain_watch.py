"""Detect repeated stationary solo sessions using observations, not action counts."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .play_brain_objectives import Position

_MIN_OBSERVED_SECONDS = 300
_MAX_GAP = 86400
_SPAWN_GRACE = 15


def _inventory_digest(counts: dict[str, int]) -> str:
    return hashlib.blake2s(repr(sorted(counts.items())).encode(), digest_size=16).hexdigest()


_EMPTY_BAG = _inventory_digest({})


class StationarySession(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    pos: Position
    inventory: str = Field(pattern=r"^[a-f0-9]{32}$")
    ended: float = Field(ge=0)
    count: int = Field(default=1, ge=1, le=99, strict=True)
    last_alert: float | None = Field(default=None, ge=0)
    pending: bool = False

    def same(self, pos: Position, inventory: str) -> bool:
        return inventory == self.inventory and math.dist(pos, self.pos) < 1

    def delay(self, now: float) -> int:
        if self.count < 2 or now < self.ended:
            return 0
        hours = min(6, 2 ** min(3, self.count - 2))
        return max(0, math.ceil(self.ended + hours * 3600 - now))


@dataclass
class ProgressWatch:
    history: StationarySession | None = None
    start: tuple[Position, str, float] | None = None
    observed: float = 0
    excluded: bool = False
    emitting: bool = False

    def restore(self, raw: Any, now: float) -> None:
        if self.history or not isinstance(raw, dict):
            return
        try:
            prev = StationarySession.model_validate(raw)
        except ValidationError:
            return
        if 0 <= now - prev.ended < _MAX_GAP:
            self.history = prev

    def observe(self, snap: Any, now: float, *, excluded: bool, complete: bool) -> bool:
        """Return whether durable history was cleared. Inherited RPC fields aren't samples."""
        self.excluded = self.excluded or bool(excluded)
        if not complete or not isinstance(snap.pos, tuple) or snap.inventory_counts is None:
            return False
        bag = _inventory_digest(snap.inventory_counts)
        if self.start is None:
            self.start = (snap.pos, bag, now)
        pos, initial, since = self.start
        # Spawn can precede the first inventory packet. Do not erase a saved
        # streak or mistake the subsequent slot sync for a gain, even when the
        # current session is excluded (e.g. manual connect, paused or sheltered).
        if math.dist(pos, snap.pos) >= 1:
            self.excluded = True
        elif initial == _EMPTY_BAG and 0 <= now - since < _SPAWN_GRACE:
            if not snap.inventory_counts:
                return False
            self.start = (snap.pos, bag, now)
        elif not self.excluded and initial != bag:
            self.excluded = True
        if not self.excluded:
            self.observed = now
        cleared = self.history is not None and (
            not self.history.same(snap.pos, bag) or not 0 <= now - self.history.ended < _MAX_GAP
        )
        if cleared:
            self.history = None
        return cleared

    def finish(self, now: float) -> bool:
        start, excluded = self.start, self.excluded
        self.start = None
        self.excluded = False
        if not start or excluded or not 0 <= now - self.observed <= 90:
            return False
        pos, bag, since = start
        if self.observed - since < _MIN_OBSERVED_SECONDS:
            return False
        record = StationarySession(pos=pos, inventory=bag, ended=now)
        prev = self.history
        if prev and prev.same(pos, bag) and 0 <= now - prev.ended < _MAX_GAP:
            record.count = min(99, prev.count + 1)
            record.last_alert = prev.last_alert
        record.pending = record.count >= 2 and (
            record.last_alert is None or not 0 <= now - record.last_alert < 6 * 3600
        )
        self.history = record
        return True

    def delay(self, now: float) -> int:
        return self.history.delay(now) if self.history else 0
