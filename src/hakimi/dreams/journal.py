"""Fiction-only tables in the existing encrypted-backup boundary."""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from sqlite3 import Row
from typing import TYPE_CHECKING, Any

from cryptography.fernet import InvalidToken

from ..security import Rejected
from ..sqlite_ddl import exec_ddl_statements
from .sharing import LETTER_TTL, project_card, wants_to_share
from .types import DAY, SCENE, ZONE, Browse, Draft, DreamCard, DreamSettings, Image, Window

if TYPE_CHECKING:
    from ..store import Store

SEARCH_LIMIT = 240
_SCHEMA = """
CREATE TABLE IF NOT EXISTS dream_settings (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    revision INTEGER NOT NULL, payload BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS dream_entries (
    window TEXT PRIMARY KEY, id TEXT UNIQUE, day TEXT, rest_kind TEXT,
    created_at REAL, wake_at REAL,
    fresh_at REAL, expires_at REAL, pinned_at REAL, reviewed_at REAL, polished INTEGER DEFAULT 0,
    settled_at REAL, afterglow_until REAL, payload BLOB
);
CREATE INDEX IF NOT EXISTS dream_date
    ON dream_entries(day DESC, created_at DESC) WHERE payload IS NOT NULL;
CREATE INDEX IF NOT EXISTS dream_wake
    ON dream_entries(wake_at) WHERE settled_at IS NULL AND payload IS NOT NULL;
CREATE TABLE IF NOT EXISTS dream_letters (
    window TEXT PRIMARY KEY, sent_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dream_share_clock (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), next_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dream_passes (
    window TEXT PRIMARY KEY, day TEXT NOT NULL, token TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dream_pass_day ON dream_passes(day);
"""
_LIVE = "payload IS NOT NULL AND (pinned_at IS NOT NULL OR expires_at>?)"
# An offer can be withdrawn even when temporarily hidden by low clarity or clock skew.
_OFFER = "EXISTS(SELECT 1 FROM dream_letters l WHERE l.window=dream_entries.window AND l.sent_at>?)"
# The opaque primary key survives deletion. No original content, ID, or active hint survives.
_FORGET = """UPDATE dream_entries SET id=NULL,day=NULL,rest_kind=NULL,created_at=NULL,wake_at=NULL,
    fresh_at=NULL,expires_at=NULL,pinned_at=NULL,reviewed_at=NULL,polished=0,
    settled_at=NULL,afterglow_until=NULL,payload=NULL WHERE """


def local_day(now: float) -> str:
    return datetime.fromtimestamp(now, ZONE).date().isoformat()


def clarity(row: Row, now: float) -> float:
    clock = min(now, row["pinned_at"]) if row["pinned_at"] is not None else now
    age = max(0.0, clock - row["fresh_at"])
    lifespan = max(1.0, row["expires_at"] - row["fresh_at"])
    return round(max(0.0, 1 - age / lifespan), 4)


def cooldown(row: Row, now: float) -> int:
    last = row["reviewed_at"]
    return 0 if last is None else max(0, math.ceil(DAY - max(0.0, now - last)))


class Journal:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def initialize(self) -> None:
        async with self.store.transaction():
            await exec_ddl_statements(self.store.db, _SCHEMA)

    def _context(self, *parts: object) -> str:
        return self.store.vault.digest("dreams-v2", self.store.s.namespace, *parts)

    async def settings_tx(self) -> tuple[DreamSettings, int]:
        row = await self.store.one("SELECT revision,payload FROM dream_settings WHERE singleton=1")
        if row is None:
            return DreamSettings(), 0
        revision = row["revision"]
        data = self.store.vault.open(self._context("settings", revision), row["payload"])
        return DreamSettings.model_validate(data), revision

    async def save(self, policy: DreamSettings, revision: int, now: float) -> int:
        async with self.store.transaction():
            _, current = await self.settings_tx()
            if current != revision:
                raise Rejected("dream_revision_conflict")
            revision += 1
            sealed = self.store.vault.seal(self._context("settings", revision), policy.model_dump())
            await self.store.db.execute(
                "INSERT OR REPLACE INTO dream_settings VALUES (1,?,?)", (revision, sealed)
            )
            if not policy.shares:
                await self.store.db.execute("DELETE FROM dream_letters")
            if not policy.enabled or not policy.afterglow:
                await self.store.db.execute(
                    "UPDATE dream_entries SET settled_at=COALESCE(settled_at,?),"
                    "afterglow_until=NULL "
                    "WHERE payload IS NOT NULL AND "
                    "(settled_at IS NULL OR afterglow_until IS NOT NULL)",
                    (now,),
                )
            return revision

    def _seal(self, key: str, entry_id: str, draft: Draft) -> bytes:
        return self.store.vault.seal(
            self._context("entry", key, entry_id), draft.model_dump(mode="json")
        )

    def _draft(self, row: Row) -> Draft | None:
        try:
            data = self.store.vault.open(
                self._context("entry", row["window"], row["id"]), row["payload"]
            )
            data["images"] = tuple(data["images"])
            if "stage" not in data and row["rest_kind"] == "day_rest":
                data["stage"] = "nap"
            return Draft.model_validate(data)
        except (InvalidToken, Rejected, KeyError, TypeError, ValueError):
            return None

    async def occupied_tx(self, key: str) -> bool:
        return bool(await self.store.one("SELECT 1 FROM dream_entries WHERE window=?", (key,)))

    async def skip_tx(self, key: str) -> None:
        await self.store.db.execute(
            "INSERT INTO dream_entries(window) VALUES (?) ON CONFLICT(window) DO NOTHING", (key,)
        )

    async def insert_tx(
        self,
        window: Window,
        draft: Draft,
        policy: DreamSettings,
        now: float,
        *,
        polished: bool = False,
    ) -> str | None:
        entry_id = uuid.uuid4().hex
        cursor = await self.store.db.execute(
            "INSERT INTO dream_entries(window,id,day,rest_kind,created_at,wake_at,fresh_at,"
            "expires_at,settled_at,payload,polished) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(window) DO NOTHING",
            (
                window.key,
                entry_id,
                local_day(now),
                window.kind,
                now,
                window.end,
                now,
                now + policy.retention_days * DAY,
                None if policy.afterglow else now,
                self._seal(window.key, entry_id, draft),
                int(polished),
            ),
        )
        if not cursor.rowcount:
            return None
        await self.store.db.execute(
            "UPDATE dream_entries SET afterglow_until=NULL WHERE afterglow_until IS NOT NULL"
        )
        if wants_to_share(policy, window.key, draft):
            # The clock has no entry ID and survives revoke, delete, disable and NTP rollback.
            claimed = await self.store.db.execute(
                "INSERT INTO dream_share_clock VALUES(1,?) ON CONFLICT(singleton) "
                "DO UPDATE SET next_at=excluded.next_at WHERE next_at<=?",
                (now + policy.share_cooldown_hours * 3600, now),
            )
            if claimed.rowcount:
                await self.store.db.execute(
                    "INSERT INTO dream_letters VALUES(?,?)", (window.key, now)
                )
                await self.store.db.execute(
                    "DELETE FROM dream_letters WHERE window NOT IN "
                    "(SELECT window FROM dream_letters ORDER BY sent_at DESC LIMIT 3)"
                )
        return entry_id

    async def public_progress_tx(self, now: float) -> list[dict[str, Any]]:
        """Only awakened fiction, without entry keys, source images or attribution proofs."""
        rows = await self.store.all(
            "SELECT * FROM dream_entries WHERE payload IS NOT NULL AND expires_at>? "
            "AND created_at<=? AND wake_at<=? AND settled_at<=? "
            "ORDER BY created_at DESC,rowid DESC LIMIT 5",
            (now, now, now, now),
        )
        return [
            {
                "day": row["day"],
                **draft.model_dump(
                    include={"kind", "world", "chapter", "guest", "theme", "mood", "title"}
                ),
                "summary": draft.body[:90],
            }
            for row in rows
            if (draft := self._draft(row))
        ]

    async def revoke(self, entry_id: str, now: float) -> None:
        async with self.store.transaction():
            row = await self._entry_tx(entry_id, now)
            await self.store.db.execute(
                "DELETE FROM dream_letters WHERE window=?", (row["window"],)
            )

    async def cards(self, now: float) -> list[DreamCard] | None:
        async with self.store.lock:
            policy, _ = await self.settings_tx()
            if not policy.shares:
                return None
            rows = await self.store.all(
                "SELECT e.* FROM dream_letters l JOIN dream_entries e USING(window) "
                f"WHERE {_LIVE} AND l.sent_at>? AND l.sent_at<=? ORDER BY l.sent_at DESC LIMIT 3",
                (now, now - LETTER_TTL, now),
            )
            return [
                card
                for row in rows
                if (draft := self._draft(row))
                and (card := project_card(draft, now - row["created_at"], clarity(row, now)))
            ]

    async def history_tx(self, now: float, echoes: bool) -> tuple[list[Draft], list[Image]]:
        recent = await self.store.all(
            f"SELECT * FROM dream_entries WHERE {_LIVE} AND created_at<=? "
            "ORDER BY created_at DESC,rowid DESC LIMIT ?",
            (now, now, 64 if echoes else 8),
        )
        drafts = [d for row in recent if (d := self._draft(row))]
        return drafts, await self.echoes_tx(now) if echoes else []

    async def echoes_tx(self, now: float) -> list[Image]:
        older = await self.store.all(
            f"SELECT * FROM dream_entries WHERE {_LIVE} AND created_at<=? "
            "ORDER BY created_at DESC,rowid DESC LIMIT 4",
            (now, now - 8 * DAY),
        )
        return [
            Image(
                motif=i.motif,
                origin="echo",
                day=row["day"],
                proof=self._context("echo", row["id"])[:32],
            )
            for row in older
            if (draft := self._draft(row))
            for i in draft.images
        ]

    async def prune(self, now: float) -> None:
        where = "payload IS NOT NULL AND pinned_at IS NULL AND expires_at<=?"
        async with self.store.lock:
            if not await self.store.one(
                f"SELECT 1 FROM dream_entries WHERE {where} LIMIT 1", (now,)
            ):
                return
        async with self.store.transaction():
            await self.store.db.execute(
                "DELETE FROM dream_letters WHERE window IN "
                f"(SELECT window FROM dream_entries WHERE {where})",
                (now,),
            )
            await self.store.db.execute(_FORGET + where, (now,))

    async def overview(self, now: float) -> dict[str, Any]:
        async with self.store.lock:
            policy, revision = await self.settings_tx()
            stats = await self.store.one(
                "SELECT COUNT(*) total, COUNT(pinned_at) favorites, "
                "COALESCE(SUM(polished),0) polished "
                f"FROM dream_entries WHERE {_LIVE}",
                (now,),
            )
            day = local_day(now)
            calls = await self._calls_tx(day)
            today, month = await self.store.budget.work_cost_tx(SCENE, day)
        return {
            "settings": policy.model_dump(),
            "revision": revision,
            "stats": {
                **dict(stats),
                "calls": calls,
                "daily_usd": today / 1e6,
                "monthly_usd": month / 1e6,
            },
        }

    def _view(
        self, row: Row, now: float, *, detail: bool = False, draft: Draft | None = None
    ) -> dict[str, Any]:
        draft = draft or self._draft(row)
        view = {
            "id": row["id"],
            "rest_kind": row["rest_kind"],
            "day": row["day"],
            "created_at": row["created_at"],
            "favorite": row["pinned_at"] is not None,
            "polished": bool(row["polished"]),
            "clarity": clarity(row, now),
            "cooldown_seconds": cooldown(row, now),
            "reality": "fiction",
        }
        if not detail:
            view["shared"] = bool(row["offered"])
        if not draft:
            return {**view, "unavailable": True}
        if detail:
            return {**view, **draft.public_view()}
        return {
            **view,
            "kind": draft.kind,
            "stage": draft.stage,
            "chapter": draft.chapter,
            "title": draft.title,
            "world": draft.world,
            "style": draft.style,
            "motifs": [i.motif for i in draft.images],
        }

    async def browse(self, query: Browse, now: float) -> dict[str, Any]:
        where = [_LIVE]
        params: list[float | str | bool] = [now]
        if query.shared is not None:
            where.append(_OFFER if query.shared else "NOT " + _OFFER)
            params.append(now - LETTER_TTL)
        if query.favorite is not None:
            where.append("pinned_at IS NOT NULL" if query.favorite else "pinned_at IS NULL")
        for clause, value in (
            ("rest_kind=?", query.rest_kind),
            ("polished=?", query.polished),
            ("day>=?", query.since and query.since.isoformat()),
            ("day<=?", query.until and query.until.isoformat()),
        ):
            if value is not None:
                where.append(clause)
                params.append(value)
        keyword = query.keyword.strip().casefold()
        limit, offset = (SEARCH_LIMIT, 0) if keyword else (query.limit, query.offset)
        sql = " FROM dream_entries WHERE " + " AND ".join(where)
        async with self.store.lock:
            count = await self.store.one("SELECT COUNT(*)" + sql, tuple(params))
            rows = await self.store.all(
                "SELECT *, "
                + _OFFER
                + " AS offered"
                + sql
                + " ORDER BY day DESC,created_at DESC,rowid DESC LIMIT ? OFFSET ?",
                (now - LETTER_TTL, *params, limit, offset),
            )
        if not keyword:
            return {"total": count[0], "items": [self._view(r, now) for r in rows]}
        # Search only the newest filtered window. Offset pages the hits, never
        # moves the decrypt window. Reuse the decoded draft for each result.
        items = []
        matches = 0
        for row in rows:
            if not (draft := self._draft(row)):
                continue
            fields = (
                draft.title,
                draft.body,
                draft.world,
                draft.style,
                draft.guest or "",
                *(i.motif for i in draft.images),
            )
            if any(keyword in v.casefold() for v in fields):
                if query.offset <= matches < query.offset + query.limit:
                    items.append(self._view(row, now, draft=draft))
                matches += 1
        return {
            "total": matches,
            "items": items,
            "searched": len(rows),
            "truncated": count[0] > len(rows),
        }

    async def images_tx(self, entry_id: str, now: float) -> tuple[Image, Image]:
        draft = self._draft(await self._entry_tx(entry_id, now))
        if not draft:
            raise Rejected("dream_unavailable")
        return draft.images

    async def _entry_tx(self, entry_id: str, now: float) -> Row:
        row = await self.store.one(
            f"SELECT * FROM dream_entries WHERE id=? AND {_LIVE}", (entry_id, now)
        )
        if not row:
            raise Rejected("dream_not_found")
        return row

    async def detail(self, entry_id: str, now: float) -> dict[str, Any]:
        async with self.store.lock:
            row = await self._entry_tx(entry_id, now)
            view = self._view(row, now, detail=True)
            view["shared"] = bool(
                await self.store.one(
                    "SELECT 1 FROM dream_letters WHERE window=? AND sent_at>?",
                    (row["window"], now - LETTER_TTL),
                )
            )
            return view

    async def delete(self, entry_id: str) -> None:
        async with self.store.transaction():
            await self.store.db.execute(
                "DELETE FROM dream_letters WHERE window="
                "(SELECT window FROM dream_entries WHERE id=?)",
                (entry_id,),
            )
            await self.store.db.execute(_FORGET + "id=?", (entry_id,))

    async def favorite(self, entry_id: str, pinned: bool, now: float) -> None:
        async with self.store.transaction():
            row = await self._entry_tx(entry_id, now)
            since = row["pinned_at"]
            if pinned and since is None:
                await self.store.db.execute(
                    "UPDATE dream_entries SET pinned_at=? WHERE id=?",
                    (max(now, row["fresh_at"]), entry_id),
                )
            elif not pinned and since is not None:
                paused = max(0.0, now - since)
                await self.store.db.execute(
                    "UPDATE dream_entries SET pinned_at=NULL,fresh_at=fresh_at+?,"
                    "expires_at=expires_at+? "
                    "WHERE id=?",
                    (paused, paused, entry_id),
                )

    async def rewarm(self, entry_id: str, now: float) -> None:
        async with self.store.transaction():
            row = await self._entry_tx(entry_id, now)
            if cooldown(row, now):
                raise Rejected("dream_cooldown")
            policy, _ = await self.settings_tx()
            fresh = max(now, row["fresh_at"])
            await self.store.db.execute(
                "UPDATE dream_entries SET reviewed_at=?,fresh_at=?,expires_at=?,"
                "pinned_at=CASE WHEN pinned_at IS NOT NULL THEN ? END WHERE id=?",
                (fresh, fresh, fresh + policy.retention_days * DAY, fresh, entry_id),
            )

    async def _calls_tx(self, day: str) -> int:
        row = await self.store.one("SELECT COUNT(*) FROM dream_passes WHERE day=?", (day,))
        return int(row[0])

    async def authorize(self, entry_id: str, revision: int, token: str, now: float) -> None:
        """One logical generation, including provider fallback, per window."""
        async with self.store.transaction():
            policy, current = await self.settings_tx()
            if not policy.enabled or current != revision or policy.mode != "assisted":
                raise Rejected("dream_pass_disabled")
            row = await self._entry_tx(entry_id, now)
            previous = await self.store.one(
                "SELECT token FROM dream_passes WHERE window=?", (row["window"],)
            )
            if previous and previous[0] == token:
                return
            day = local_day(now)
            if previous or row["polished"] or await self._calls_tx(day) >= policy.daily_calls:
                raise Rejected("dream_pass_exhausted")
            await self.store.db.execute(
                "INSERT INTO dream_passes VALUES (?,?,?)", (row["window"], day, token)
            )

    async def replace_body(
        self, entry_id: str, revision: int, token: str, body: str, now: float
    ) -> bool:
        async with self.store.transaction():
            policy, current = await self.settings_tx()
            if current != revision or not policy.enabled or policy.mode != "assisted":
                return False
            row = await self.store.one(
                f"SELECT * FROM dream_entries WHERE id=? AND {_LIVE} AND polished=0 AND "
                "EXISTS(SELECT 1 FROM dream_passes p WHERE p.window=dream_entries.window "
                "AND p.token=?)",
                (entry_id, now, token),
            )
            if not row or not (draft := self._draft(row)):
                return False
            sealed = self._seal(row["window"], entry_id, draft.model_copy(update={"body": body}))
            await self.store.db.execute(
                "UPDATE dream_entries SET payload=?,polished=1 WHERE id=?", (sealed, entry_id)
            )
            return True

    async def has_wake(self, now: float, *, read_hint: bool) -> bool:
        async with self.store.lock:
            # The minute worker only probes the small partial index of unresolved windows.
            if await self.store.one(
                "SELECT 1 FROM dream_entries WHERE settled_at IS NULL "
                "AND payload IS NOT NULL LIMIT 1"
            ):
                return True
            return read_hint and bool(
                await self.store.one(
                    "SELECT 1 FROM dream_entries WHERE afterglow_until>? LIMIT 1", (now,)
                )
            )

    async def settle_tx(self, now: float, *, idle: bool) -> None:
        """Resolve the first observed wake once. Missed and busy wakes are discarded."""
        latest = await self.store.one(
            f"SELECT id,wake_at FROM dream_entries WHERE {_LIVE} AND settled_at IS NULL "
            "AND created_at<=? ORDER BY created_at DESC LIMIT 1",
            (now, now),
        )
        if latest is None:
            return
        until = None
        if idle and 0 <= now - latest["wake_at"] < 1200:
            until = min(now + 900, latest["wake_at"] + 1200)
        await self.store.db.execute(
            "UPDATE dream_entries SET settled_at=?, afterglow_until=CASE WHEN id=? THEN ? END "
            "WHERE settled_at IS NULL AND payload IS NOT NULL AND created_at<=?",
            (now, latest["id"], until, now),
        )

    async def hint_tx(self, now: float) -> dict[str, str] | None:
        row = await self.store.one(
            f"SELECT * FROM dream_entries WHERE {_LIVE} AND settled_at<=? AND afterglow_until>? "
            "ORDER BY settled_at DESC LIMIT 1",
            (now, now, now),
        )
        if row and (draft := self._draft(row)):
            return {"reality": "fiction", "mood": draft.mood, "theme": draft.theme}
        return None

    async def projection(self, now: float) -> list[dict[str, Any]]:
        async with self.store.lock:
            rows = await self.store.all(
                f"SELECT * FROM dream_entries WHERE {_LIVE} ORDER BY created_at DESC LIMIT 256",
                (now,),
            )
        return [
            {
                "id": "dream:" + self._context("projection", row["id"])[:24],
                "label": draft.images[0].motif,
                "world": draft.world,
                "weight": clarity(row, now),
                "ts": row["created_at"],
                "age_days": max(0.0, (now - row["created_at"]) / DAY),
                "pinned": row["pinned_at"] is not None,
            }
            for row in rows
            if (draft := self._draft(row))
        ]
