"""One sealed, screened result per task/day/slot. Callers own the store transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, get_args

from cryptography.fernet import InvalidToken

from .security import Rejected

if TYPE_CHECKING:
    from .store import Store

RevisionSlot = Literal["afternoon", "midday", "evening"]
REVISION_SLOTS = get_args(RevisionSlot)

SCHEMA = """
CREATE TABLE IF NOT EXISTS automation_staging (
    kind TEXT NOT NULL, day TEXT NOT NULL, slot TEXT NOT NULL,
    item_id TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, expires_at REAL NOT NULL,
    payload BLOB, PRIMARY KEY(kind, day, slot)
);
CREATE INDEX IF NOT EXISTS automation_expiry ON automation_staging(expires_at);
"""


def _context(store: Store, kind, day, slot, item_id, expires, binding):
    return store.vault.digest(
        "automation-staging-v1", store.s.namespace, kind, day, slot, item_id, expires, binding
    )


async def put_tx(
    store: Store, data: dict, created: float, expires: float, *, slot: str = "", binding: str = ""
) -> bool:
    kind, day, item_id = data["kind"], data["day"], data["id"]
    sealed = store.vault.seal(_context(store, kind, day, slot, item_id, expires, binding), data)
    # NULL is a tombstone. A new inbox ID cannot replay a consumed slot.
    cur = await store.db.execute(
        "INSERT INTO automation_staging(kind,day,slot,item_id,created_at,expires_at,payload) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(kind,day,slot) DO UPDATE SET "
        "item_id=excluded.item_id,created_at=excluded.created_at,"
        "expires_at=excluded.expires_at,payload=excluded.payload "
        "WHERE automation_staging.payload IS NOT NULL "
        "AND excluded.created_at>=automation_staging.created_at",
        (kind, day, slot, item_id, created, expires, sealed),
    )
    return cur.rowcount == 1


async def read_tx(
    store: Store, kind: str, day: str, now: float, *, slot: str = "", binding: str = ""
) -> dict | None:
    row = await store.one(
        "SELECT s.item_id,s.expires_at,s.payload FROM automation_staging s "
        "JOIN automation_inbox_receipts r ON r.item_id=s.item_id AND r.kind=s.kind "
        "WHERE s.kind=? AND s.day=? AND s.slot=? AND s.payload IS NOT NULL "
        "AND s.expires_at>? AND r.status='applied'",
        (kind, day, slot, now),
    )
    if not row:
        return None
    context = _context(store, kind, day, slot, row["item_id"], row["expires_at"], binding)
    try:
        data = store.vault.open(context, row["payload"])
        if isinstance(data, dict) and data.get("id") == row["item_id"]:
            return data
    except (InvalidToken, Rejected, TypeError, ValueError, KeyError):
        pass
    return None


async def consume_tx(store: Store, item_id: str) -> None:
    await store.db.execute("UPDATE automation_staging SET payload=NULL WHERE item_id=?", (item_id,))
