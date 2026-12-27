"""Identify the unit of work responsible for a ledger reservation, across async calls."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class WorkLimit:
    """Additional caps for the entire root, including retries and output review."""

    daily_usd: Decimal
    monthly_usd: Decimal
    before_dispatch: Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class ModelWork:
    kind: str
    key: str
    root_kind: str
    root_key: str
    limit: WorkLimit | None = None


_current: ContextVar[ModelWork | None] = ContextVar("hakimi_model_work", default=None)


@contextmanager
def model_work(
    kind: str, key: str | None = None, *, independent: bool = False, limit: WorkLimit | None = None
) -> Iterator[ModelWork]:
    """Use application names and opaque IDs. Independently scheduled jobs own their root."""
    parent = None if independent else _current.get()
    if parent is not None and key is None:
        yield parent
        return
    key = key or uuid.uuid4().hex
    work = ModelWork(
        kind,
        key,
        parent.root_kind if parent else kind,
        parent.root_key if parent else key,
        parent.limit if parent else limit,
    )
    token = _current.set(work)
    try:
        yield work
    finally:
        _current.reset(token)


def reservation_work(lane: str, reservation: str) -> ModelWork:
    return _current.get() or ModelWork(lane, reservation, lane, reservation)


def dispatch_limit(kind: str | None) -> WorkLimit | None:
    """Only the root generation consumes a pass. Nested safety checks share its cost cap."""
    work = _current.get()
    return work.limit if work and work.root_kind == kind else None
