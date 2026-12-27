"""One encrypted SQLite file per conversation; no cross-file history queries."""

import asyncio
import os
import re
import sqlite3
import stat
import time
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from . import dual_memory
from .audio_media import format_audio_memory_tag
from .bot_server import history_lines, is_persona_owner
from .config import Settings
from .context_budget import estimate_tokens
from .dual_memory import MAX_ENTRIES as DUAL_MAX_ENTRIES
from .dual_memory import SCHEMA as DUAL_SCHEMA
from .dual_memory import DualMemory
from .memory_client import Zone0WorldClient, Zone1SessionClient
from .models import Message
from .outbound_actions import MAX_AUDIO_GIST_CHARS, MAX_IMAGE_DIGEST_CHARS
from .public_memory import PublicMemory
from .security import Rejected
from .sqlite_ddl import exec_ddl_statements
from .store import Store

_AUDIO_TAG_RE = re.compile(r"\[语音(?:\s+(\d+)s)?\]")
_QUOTE_START = re.compile(r"\n\[引用 [^\r\n\[\]]{1,128} 的消息: ")


def apply_audio_memory_tags(
    text: str,
    durations: list[float] | None = None,
    *,
    gist: str | None = None,
) -> str:
    """Format or annotate '[语音]' placeholders as '[语音 12s]' / '[语音 12s: <gist>]'."""
    cleaned_gist = " ".join((gist or "").split())[:MAX_AUDIO_GIST_CHARS].strip() or None
    durs = list(durations or ())
    if not durs and not cleaned_gist:
        return text

    result = text
    if durs:
        idx = 0
        total = len(durs)

        def _replace(match: re.Match[str]) -> str:
            nonlocal idx
            if idx < total:
                dur = durs[idx]
                idx += 1
                attach = cleaned_gist if (cleaned_gist and idx == total) else None
                return format_audio_memory_tag(dur, attach)
            return match.group(0)

        result = _AUDIO_TAG_RE.sub(_replace, result, count=total)
        while idx < total:
            dur = durs[idx]
            idx += 1
            attach = cleaned_gist if (cleaned_gist and idx == total) else None
            tag = format_audio_memory_tag(dur, attach)
            result = f"{result} {tag}".strip() if result else tag
        return result

    # No explicit durations list, annotate the last existing [语音 ...] placeholder if present.
    matches = list(_AUDIO_TAG_RE.finditer(result))
    if matches:
        last = matches[-1]
        existing_secs = float(last.group(1)) if last.group(1) else None
        replacement = format_audio_memory_tag(existing_secs, cleaned_gist)
        return result[: last.start()] + replacement + result[last.end() :]
    tag = format_audio_memory_tag(None, cleaned_gist)
    return f"{result} {tag}".strip() if result else tag


SCHEMA = """
CREATE TABLE IF NOT EXISTS session_meta (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity BLOB NOT NULL,
  enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), migrated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS turns (
  id INTEGER PRIMARY KEY, payload BLOB NOT NULL, expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_expiry ON turns(expires);
CREATE TABLE IF NOT EXISTS recent_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, payload BLOB NOT NULL, expires REAL NOT NULL,
  quote_sources BLOB
);
CREATE TABLE IF NOT EXISTS rolling_state (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), summary BLOB, expires REAL NOT NULL DEFAULT 0,
  epoch INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
  attempt TEXT, retry_after REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS history_folds (
 id INTEGER PRIMARY KEY AUTOINCREMENT, payload BLOB NOT NULL,
 epoch INTEGER NOT NULL, expires REAL NOT NULL, attempted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS outgoing_receipts (id TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS received_messages (
 event TEXT PRIMARY KEY, payload BLOB NOT NULL, received REAL NOT NULL,
 expires REAL NOT NULL, state TEXT NOT NULL DEFAULT 'received'
);
CREATE TABLE IF NOT EXISTS interaction_chains (
 lane TEXT PRIMARY KEY, payload BLOB NOT NULL, expires REAL NOT NULL
);
"""


async def session_epoch(sessions, message: Message) -> int:
    """Read session epoch cheaply via current_epoch(), falling back to snapshot() for stubs."""
    getter = getattr(sessions, "current_epoch", None)
    if callable(getter):
        return int(await getter(message))
    return int((await sessions.snapshot(message))["epoch"])


class SessionManager:
    _EXPIRY_SWEEP_INTERVAL = 60.0

    def __init__(
        self,
        settings: Settings,
        store: Store,
        *,
        session_client: Zone1SessionClient | None = None,
        world_client: Zone0WorldClient | None = None,
    ):
        self.s, self.store, self.vault = settings, store, store.vault
        self.root = settings.data_dir / "sessions"
        self.locks = [asyncio.Lock() for _ in range(32)]
        self.create_lock = asyncio.Lock()
        if session_client is not None and not isinstance(session_client, Zone1SessionClient):
            raise TypeError("SessionManager accepts Zone1SessionClient only")
        if world_client is not None and not isinstance(world_client, Zone0WorldClient):
            raise TypeError("SessionManager accepts Zone0WorldClient only")
        self.session_client = session_client
        self._world_client = world_client
        self.dual = DualMemory(self, session_client=session_client)
        self._initialized_paths: set[Path] = set()
        self._initialized_inodes: dict[Path, tuple[int, int]] = {}
        self._file_count: int | None = None
        # key -> (next_expiry, last_sweep_wall, db_fingerprint)
        self._expiry_cache: dict[str, tuple[float | None, float, tuple[int, ...]]] = {}
        # key -> (next_maintenance_due, db_fingerprint)
        self._maintenance_cache: dict[str, tuple[float | None, tuple[int, ...]]] = {}

    def key(self, message: Message) -> str:
        if message.kind == "private" and message.conversation_id != message.user_id:
            raise Rejected("invalid_private_scope")
        return self.vault.digest("session-v2", *message.session_parts(self.s.namespace))

    def path(self, message: Message):
        return self.root / message.kind / (self.key(message) + ".sqlite3")

    def _check_not_symlink(self, path: Path) -> None:
        if path.is_symlink() or path.parent.is_symlink() or self.root.is_symlink():
            raise Rejected("invalid_session_path")

    @staticmethod
    def _db_fingerprint(path: Path) -> tuple[int, ...] | None:
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            raise Rejected("invalid_session_path")
        if not stat.S_ISREG(st.st_mode):
            return None
        wal_ino = -1
        wal_size = -1
        wal_mtime = -1
        try:
            wst = os.lstat(f"{path}-wal")
            if wst.st_size > 0:
                wal_ino = wst.st_ino
                wal_size = wst.st_size
                wal_mtime = wst.st_mtime_ns
        except OSError:
            pass
        return (
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            st.st_ctime_ns,
            wal_ino,
            wal_size,
            wal_mtime,
        )

    def _evict_initialized(self, path: Path, key: str | None = None) -> None:
        self._initialized_paths.discard(path)
        self._initialized_inodes.pop(path, None)
        self._file_count = None
        if key is not None:
            self._expiry_cache.pop(key, None)
            self._maintenance_cache.pop(key, None)

    def _is_initialized_file(self, path: Path, key: str) -> tuple[int, ...] | None:
        if path not in self._initialized_paths:
            return None
        fp = self._db_fingerprint(path)
        if fp is None or self._initialized_inodes.get(path) != (fp[0], fp[1]):
            self._evict_initialized(path, key)
            return None
        return fp

    @staticmethod
    async def _min_expiry(db) -> float | None:
        async with db.execute(
            "SELECT MIN(exp) FROM ("
            "SELECT MIN(expires) AS exp FROM recent_messages "
            "UNION ALL "
            "SELECT expires AS exp FROM rolling_state WHERE summary IS NOT NULL "
            "UNION ALL "
            "SELECT MIN(expires) AS exp FROM history_folds "
            "UNION ALL "
            "SELECT MIN(expires) AS exp FROM interaction_chains"
            ") WHERE exp IS NOT NULL"
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row and row[0] is not None else None

    @staticmethod
    async def _min_maintenance_due(db) -> float | None:
        async with db.execute(
            "SELECT MIN(due) FROM ("
            "SELECT MIN(expires) AS due FROM outgoing_receipts "
            "UNION ALL "
            "SELECT MIN(expires) AS due FROM received_messages "
            "UNION ALL "
            "SELECT MIN(c.created) + 5184000.0 AS due "
            "FROM cold_history_slices c JOIN memory_slice_jobs j ON j.id=c.id "
            "WHERE j.status='done' "
            "AND c.id NOT IN (SELECT 'legacy-'||id FROM history_folds) "
            "UNION ALL "
            "SELECT MIN(expires) AS due FROM member_profiles "
            "WHERE slot='state' AND locked=0 AND expires>0 "
            "UNION ALL "
            "SELECT MIN(updated) + 2592000.0 AS due FROM member_profiles "
            "WHERE deleted=1 AND locked=0 "
            "UNION ALL "
            "SELECT MIN(updated) + 7776000.0 AS due FROM member_profiles "
            "WHERE deleted=1 AND locked=1 "
            "UNION ALL "
            "SELECT MIN(updated) + 2592000.0 AS due FROM chronicle_events "
            "WHERE deleted=1 AND locked=0 "
            "UNION ALL "
            "SELECT MIN(updated) + 7776000.0 AS due FROM chronicle_events "
            "WHERE deleted=1 AND locked=1"
            ") WHERE due IS NOT NULL"
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def _needs_expiry_sweep(self, key: str, current_fp: tuple[int, ...] | None, now: float) -> bool:
        if current_fp is None:
            return True
        cached_expiry = self._expiry_cache.get(key)
        return not (
            cached_expiry is not None
            and cached_expiry[2] == current_fp
            and 0.0 <= now - cached_expiry[1] < self._EXPIRY_SWEEP_INTERVAL
            and (cached_expiry[0] is None or now < cached_expiry[0])
        )

    def _needs_fold(self, texts: list[dict], message: Message | None = None) -> bool:
        if not self.s.prefix_history_enabled or len(texts) < 2:
            return False
        self_id = (message.bot_id if message is not None else "") or self.s.onebot_self_id
        platform = message.platform if message is not None else "onebot"
        rendered = history_lines(
            texts,
            self_id,
            timezone_name=self.s.bot_timezone,
            platform=platform,
        )
        high_tokens = (
            self.store.runtime.compression.history_high_tokens
            if self.store.runtime.compression_overridden
            else self.s.history_high_tokens
        )
        return (
            estimate_tokens(rendered) >= high_tokens
            or len(rendered.encode()) > self.s.history_max_bytes
        )

    @asynccontextmanager
    async def _open_readonly(self, message: Message, key: str, path: Path):
        async with self.locks[int(key[:8], 16) % len(self.locks)]:
            self._check_not_symlink(path)
            fp = self._db_fingerprint(path)
            if fp is None:
                self._evict_initialized(path, key)
                raise FileNotFoundError(str(path))
            uri = self._readonly_uri(path)
            try:
                conn_ctx = aiosqlite.connect(uri, uri=True, isolation_level=None)
                db = await conn_ctx.__aenter__()
            except sqlite3.OperationalError:
                if self._db_fingerprint(path) is None:
                    self._evict_initialized(path, key)
                    raise FileNotFoundError(str(path)) from None
                raise
            exc_info: tuple = (None, None, None)
            try:
                await db.execute("PRAGMA busy_timeout=5000")
                await db.execute("PRAGMA query_only=ON")
                await db.execute("BEGIN")
                try:
                    try:
                        async with db.execute("SELECT identity FROM session_meta") as cur:
                            row = await cur.fetchone()
                    except sqlite3.OperationalError:
                        self._evict_initialized(path, key)
                        raise
                    if not row or self.vault.open(key, row[0]) != message.session_parts(
                        self.s.namespace
                    ):
                        if not row:
                            self._evict_initialized(path, key)
                        raise Rejected("session_identity_mismatch")
                    yield db, key
                finally:
                    if db.in_transaction:
                        await db.rollback()
            except BaseException as exc:
                exc_info = (type(exc), exc, exc.__traceback__)
                raise
            finally:
                await conn_ctx.__aexit__(*exc_info)

    @asynccontextmanager
    async def database(
        self,
        message: Message,
        *,
        preserve_history=False,
        readonly=False,
        checkpoint=False,
    ):
        key, path = self.key(message), self.path(message)
        if readonly:
            async with self._open_readonly(message, key, path) as ctx:
                yield ctx
            return
        await self.store.runtime.register(message)
        async with self.locks[int(key[:8], 16) % len(self.locks)]:
            self._check_not_symlink(path)
            current_fp = self._is_initialized_file(path, key)
            fast_path = current_fp is not None
            if not fast_path:
                async with self.create_lock:
                    self._check_not_symlink(path)
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    self.root.chmod(0o700)
                    path.parent.chmod(0o700)
                    existed = path.exists()
                    if not existed:
                        if self._file_count is None:
                            self._file_count = len(list(self.root.glob("*/*.sqlite3")))
                        if self._file_count >= self.s.session_max_files:
                            self._file_count = len(list(self.root.glob("*/*.sqlite3")))
                            if self._file_count >= self.s.session_max_files:
                                raise Rejected("session_capacity")
                    elif self._file_count is not None:
                        self._file_count = None
                    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                    os.close(fd)
                    path.chmod(0o600)
                    if not existed and self._file_count is not None:
                        self._file_count += 1
            committed = False
            caller_wrote = False
            need_sweep = False
            need_maint_refresh = False
            next_expiry: float | None = None
            next_maint_due: float | None = None
            sweep_wall: float | None = None
            cached_expiry = self._expiry_cache.get(key) if fast_path else None
            cached_maint = self._maintenance_cache.get(key) if fast_path else None
            async with aiosqlite.connect(path, isolation_level=None) as db:
                if not fast_path:
                    await db.execute("PRAGMA journal_mode=WAL")
                await db.execute("PRAGMA synchronous=FULL")
                await db.execute("PRAGMA secure_delete=ON")
                await db.execute("PRAGMA busy_timeout=5000")
                await db.execute("BEGIN IMMEDIATE")
                try:
                    if not fast_path:
                        await exec_ddl_statements(db, SCHEMA + DUAL_SCHEMA)
                        async with db.execute("PRAGMA table_info(rolling_state)") as cur:
                            columns = {row[1] for row in await cur.fetchall()}
                        if "trim_version" not in columns:
                            await db.execute(
                                "ALTER TABLE rolling_state ADD COLUMN trim_version INTEGER "
                                "NOT NULL DEFAULT 0"
                            )
                    if fast_path:
                        try:
                            async with db.execute("SELECT identity FROM session_meta") as cur:
                                row = await cur.fetchone()
                        except sqlite3.OperationalError:
                            self._evict_initialized(path, key)
                            raise
                        if not row or self.vault.open(key, row[0]) != message.session_parts(
                            self.s.namespace
                        ):
                            if not row:
                                self._evict_initialized(path, key)
                            raise Rejected("session_identity_mismatch")
                    else:
                        async with db.execute(
                            "SELECT identity,enabled,migrated FROM session_meta"
                        ) as cur:
                            row = await cur.fetchone()
                        if row:
                            if self.vault.open(key, row[0]) != message.session_parts(
                                self.s.namespace
                            ):
                                raise Rejected("session_identity_mismatch")
                        else:
                            await db.execute(
                                "INSERT INTO session_meta VALUES (1,?,?,0)",
                                (
                                    self.vault.seal(key, message.session_parts(self.s.namespace)),
                                    int(self.s.session_default_enabled),
                                ),
                            )
                        if not row or not row[2]:
                            await self._migrate_private(db, message, key)
                            await db.execute("UPDATE session_meta SET migrated=1")
                        async with db.execute("SELECT 1 FROM rolling_state") as cur:
                            migrated = await cur.fetchone()
                        if not migrated:
                            await db.execute("INSERT INTO rolling_state(singleton) VALUES (1)")
                            async with db.execute(
                                "SELECT payload,expires FROM turns ORDER BY id"
                            ) as cur:
                                old = await cur.fetchall()
                            for item in old:
                                turn = self.vault.open(key, item[0])
                                for role in ("user", "assistant"):
                                    await db.execute(
                                        "INSERT INTO recent_messages(payload,expires) VALUES (?,?)",
                                        (
                                            self.vault.seal(
                                                key,
                                                {
                                                    "role": role,
                                                    "text": turn[role],
                                                    "speaker": "历史成员"
                                                    if role == "user"
                                                    else "哈基米",
                                                },
                                            ),
                                            item[1],
                                        ),
                                    )
                            await db.execute("DELETE FROM turns")
                        async with db.execute("PRAGMA table_info(recent_messages)") as cur:
                            history_columns = {row[1] for row in await cur.fetchall()}
                        if "quote_sources" not in history_columns:
                            await db.execute(
                                "ALTER TABLE recent_messages ADD COLUMN quote_sources BLOB"
                            )
                            if message.platform == "onebot":
                                await self._migrate_quote_sources(db, message, key)
                        await db.execute("DELETE FROM turns WHERE expires<=?", (time.time(),))
                        await self.dual.migrate(db, key)
                    if not preserve_history:
                        now = time.time()
                        need_sweep = not (
                            fast_path
                            and cached_expiry is not None
                            and cached_expiry[2] == current_fp
                            and 0.0 <= now - cached_expiry[1] < self._EXPIRY_SWEEP_INTERVAL
                            and (cached_expiry[0] is None or now < cached_expiry[0])
                        )
                        if need_sweep:
                            sweep_wall = now
                            if self.s.prefix_history_enabled:
                                async with db.execute(
                                    "SELECT id,payload FROM recent_messages WHERE expires<=? "
                                    "ORDER BY id",
                                    (now,),
                                ) as cur:
                                    raw_expired = await cur.fetchall()
                                if raw_expired:
                                    expired_rows = [
                                        {**self.vault.open(key, r[1]), "seq": r[0]}
                                        for r in raw_expired
                                    ]
                                    async with db.execute("SELECT epoch FROM rolling_state") as cur:
                                        epoch = (await cur.fetchone())[0]
                                    await self.dual.append_slice(
                                        db, key, expired_rows, epoch, "expiry"
                                    )
                            expired = await db.execute(
                                "DELETE FROM recent_messages WHERE expires<=?", (now,)
                            )
                            if expired.rowcount:
                                await db.execute(
                                    "UPDATE rolling_state SET trim_version=trim_version+1"
                                )
                                await db.execute("DELETE FROM interaction_chains")
                            await db.execute(
                                "UPDATE rolling_state SET "
                                "summary=NULL,version=version+1 WHERE summary IS NOT NULL AND "
                                "expires<=?",
                                (now,),
                            )
                            await db.execute("DELETE FROM history_folds WHERE expires<=?", (now,))
                            await db.execute(
                                "DELETE FROM interaction_chains WHERE expires<=?", (now,)
                            )
                    changes_before_yield = db.total_changes
                    yield db, key
                    caller_wrote = db.total_changes != changes_before_yield
                    if (not preserve_history and (need_sweep or caller_wrote)) or (
                        not fast_path and not caller_wrote
                    ):
                        next_expiry = await self._min_expiry(db)
                    need_maint_refresh = (
                        not preserve_history
                        and (need_sweep or caller_wrote or cached_maint is None or checkpoint)
                    ) or (not fast_path and not caller_wrote)
                    if need_maint_refresh:
                        next_maint_due = await self._min_maintenance_due(db)
                    await db.commit()
                    committed = True
                    if checkpoint:
                        await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except BaseException:
                    await db.rollback()
                    self._expiry_cache.pop(key, None)
                    self._maintenance_cache.pop(key, None)
                    raise
            if committed:
                post_fp = self._db_fingerprint(path)
                if post_fp is not None:
                    self._initialized_paths.add(path)
                    self._initialized_inodes[path] = (post_fp[0], post_fp[1])
                    if preserve_history:
                        if caller_wrote:
                            self._expiry_cache.pop(key, None)
                            self._maintenance_cache.pop(key, None)
                        elif not fast_path:
                            self._expiry_cache[key] = (next_expiry, time.time(), post_fp)
                            self._maintenance_cache[key] = (next_maint_due, post_fp)
                        else:
                            if cached_expiry is not None:
                                self._expiry_cache[key] = (
                                    cached_expiry[0],
                                    cached_expiry[1],
                                    post_fp,
                                )
                            if cached_maint is not None:
                                self._maintenance_cache[key] = (cached_maint[0], post_fp)
                    else:
                        if need_sweep or caller_wrote:
                            last_wall = (
                                sweep_wall
                                if sweep_wall is not None
                                else (
                                    cached_expiry[1] if cached_expiry is not None else time.time()
                                )
                            )
                            self._expiry_cache[key] = (next_expiry, last_wall, post_fp)
                        elif cached_expiry is not None:
                            self._expiry_cache[key] = (
                                cached_expiry[0],
                                cached_expiry[1],
                                post_fp,
                            )
                        if need_maint_refresh:
                            self._maintenance_cache[key] = (next_maint_due, post_fp)
                        elif cached_maint is not None:
                            self._maintenance_cache[key] = (cached_maint[0], post_fp)

    async def _migrate_quote_sources(self, db, message: Message, key: str) -> None:
        """An earlier recall removed its own row but left copies in expanded replies."""
        after = 0
        trimmed = False
        while True:
            async with db.execute(
                "SELECT id,payload FROM recent_messages WHERE id>? ORDER BY id LIMIT 64", (after,)
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                break
            after = rows[-1][0]
            candidates = []
            for seq, blob in rows:
                item = self.vault.open(key, blob)
                if item.get("role") != "user" or not (event_id := item.get("event_id")):
                    continue
                match = _QUOTE_START.search(item["text"])
                if not match:
                    continue
                event = self.store.event_key(message.model_copy(update={"event_id": event_id}))
                candidates.append((seq, blob, item, match.start(), event))
            if not candidates:
                continue
            # A live receipt can prove a single-level reply (or a literal
            # marker), but not the sources of an old expanded chain.
            events = [row[-1] for row in candidates]
            receipts = {}
            async with db.execute(
                "SELECT event,payload FROM received_messages WHERE state='screened' AND expires>? "
                f"AND event IN ({','.join('?' for _ in events)})",
                (time.time(), *events),
            ) as cur:
                for event, payload in await cur.fetchall():
                    raw = self.vault.open(key + ":incoming:" + event, payload)
                    try:
                        original = Message.model_validate(raw)
                    except ValueError:
                        continue
                    if original.context_expanded and not original.untracked_quote_chain:
                        receipts[event] = original
            if receipts:
                async with self.store.lock:
                    withdrawn = await self.store.groups.withdrawn_events(receipts.items())
                for event in withdrawn:
                    receipts.pop(event)
            updates = []
            audio_tag_re = re.compile(r"\[语音(?: \d+s(?:: [^\]]*)?)?\]")
            for seq, blob, item, start, event in candidates:
                original = receipts.get(event)
                expected_text = (
                    original.text + (" [附图]" if original.images else "") if original else ""
                )
                if original and (
                    item["text"] == expected_text
                    or audio_tag_re.sub("[语音]", item["text"])
                    == audio_tag_re.sub("[语音]", expected_text)
                ):
                    sources = self.vault.seal(key + ":quotes:" + event, original.quoted_event_ids)
                else:
                    had_image_tag = item["text"].endswith(" [附图]")
                    kept = item["text"][:start]
                    if had_image_tag and not kept.endswith(" [附图]"):
                        kept += " [附图]"
                    item["text"] = kept
                    blob = self.vault.seal(key, item)
                    sources = None
                    trimmed = True
                updates.append((blob, sources, seq))
            await db.executemany(
                "UPDATE recent_messages SET payload=?,quote_sources=? WHERE id=?", updates
            )
        if trimmed:
            await db.execute("DELETE FROM interaction_chains")
            await db.execute("UPDATE rolling_state SET trim_version=trim_version+1")

    async def _migrate_private(self, db, message: Message, key: str):
        # Legacy group memory was per-user. Never merge it into a shared group session.
        if message.kind != "private":
            return
        scope = self.store.scope(message)
        async with self.store.lock:
            consent = await self.store.one("SELECT enabled FROM consent WHERE scope=?", (scope,))
            rows = await self.store.all(
                "SELECT payload,expires FROM memory WHERE scope=? AND expires>? "
                "ORDER BY id DESC LIMIT ?",
                (scope, time.time(), self.s.session_turns),
            )
        if consent is not None:
            await db.execute("UPDATE session_meta SET enabled=?", (consent[0],))
        if consent and consent[0]:
            for row in reversed(rows):
                await db.execute(
                    "INSERT INTO turns(payload,expires) VALUES (?,?)",
                    (
                        self.vault.seal(key, self.vault.open(scope, row[0])),
                        row[1],
                    ),
                )
        # Legacy rows expire in the original Store. Keeping them until then makes migration
        # crash-safe without a transaction spanning two independent SQLite files.

    async def history(self, message: Message) -> list[dict]:
        snapshot = await self.snapshot(message)
        items = snapshot["recent_messages"]
        # Odd-sized windows can start with an assistant message; never relabel roles.
        return [
            {"user": items[n]["text"], "assistant": items[n + 1]["text"]}
            for n in range(len(items) - 1)
            if items[n]["role"] == "user" and items[n + 1]["role"] == "assistant"
        ]

    @staticmethod
    def _readonly_uri(path: Path) -> str:
        return f"{path.absolute().as_uri()}?mode=ro"

    async def current_epoch(self, message: Message) -> int:
        key, path = self.key(message), self.path(message)
        async with self.locks[int(key[:8], 16) % len(self.locks)]:
            self._check_not_symlink(path)
            if self._is_initialized_file(path, key) is not None:
                uri = self._readonly_uri(path)
                try:
                    async with aiosqlite.connect(uri, uri=True, isolation_level=None) as db:
                        await db.execute("PRAGMA busy_timeout=5000")
                        async with db.execute(
                            "SELECT m.identity, r.epoch FROM session_meta m, rolling_state r"
                        ) as cur:
                            row = await cur.fetchone()
                    if row is not None:
                        if self.vault.open(key, row[0]) != message.session_parts(self.s.namespace):
                            raise Rejected("session_identity_mismatch")
                        return int(row[1])
                except sqlite3.OperationalError:
                    pass
                self._evict_initialized(path, key)
        async with self.database(message) as (db, _key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                return int((await cur.fetchone())[0])

    async def private_request_window(self, message: Message) -> tuple[int, list[dict]]:
        """Six recent entries in one consenting private session, without opening summaries."""
        if message.kind != "private":
            raise Rejected("invalid_private_scope")
        path = self.path(message)
        self._check_not_symlink(path)
        if not path.exists():
            return 0, []
        try:
            async with self.database(message, preserve_history=True, readonly=True) as (db, key):
                async with db.execute(
                    "SELECT epoch,enabled FROM rolling_state,session_meta"
                ) as cur:
                    epoch, enabled = await cur.fetchone()
                if not enabled:
                    return epoch, []
                async with db.execute(
                    "SELECT id,payload FROM recent_messages WHERE expires>? "
                    "ORDER BY id DESC LIMIT 6",
                    (time.time(),),
                ) as cur:
                    return epoch, [
                        {**self.vault.open(key, blob), "seq": seq}
                        for seq, blob in await cur.fetchall()
                    ]
        except FileNotFoundError:
            return 0, []

    async def snapshot(self, message: Message) -> dict:
        key, path = self.key(message), self.path(message)
        self._check_not_symlink(path)
        now = time.time()
        current_fp = self._is_initialized_file(path, key)
        if (
            current_fp is not None
            and not self._needs_expiry_sweep(key, current_fp, now)
            and getattr(self.database, "__func__", None) is SessionManager.database
        ):
            try:
                async with self.database(message, readonly=True) as (db, key):
                    async with db.execute("SELECT enabled FROM session_meta") as cur:
                        enabled = bool((await cur.fetchone())[0])
                    async with db.execute(
                        "SELECT id,payload FROM recent_messages ORDER BY id"
                    ) as cur:
                        rows = await cur.fetchall()
                    decoded = [{**self.vault.open(key, row[1]), "seq": row[0]} for row in rows]
                    if not self._needs_fold(decoded, message):
                        async with db.execute(
                            "SELECT summary,epoch,version,retry_after,trim_version "
                            "FROM rolling_state"
                        ) as cur:
                            state = await cur.fetchone()
                        async with db.execute("SELECT ready FROM memory_control") as cur:
                            dual_ready = bool((await cur.fetchone())[0])
                        chains = {}
                        if enabled:
                            async with db.execute(
                                "SELECT lane,payload,expires FROM interaction_chains "
                                "WHERE expires>?",
                                (now,),
                            ) as cur:
                                for lane, blob, exp in await cur.fetchall():
                                    chains[lane] = {
                                        **self.vault.open(f"{key}:chain:{lane}", blob),
                                        "expires": exp,
                                    }
                        return {
                            "dual_ready": dual_ready,
                            "rolling_summary": self.vault.open(key, state[0])
                            if enabled and state[0] and not dual_ready
                            else "",
                            "recent_messages": decoded if enabled else [],
                            "interaction_chains": chains,
                            "epoch": state[1],
                            "version": state[2],
                            "retry_after": state[3],
                            "history_revision": state[4],
                            "enabled": enabled,
                        }
            except FileNotFoundError:
                pass
        async with self.database(message) as (db, key):
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                enabled = bool((await cur.fetchone())[0])
            await self._fold_history(db, key, message)
            async with db.execute(
                "SELECT summary,epoch,version,retry_after,trim_version FROM rolling_state"
            ) as cur:
                state = await cur.fetchone()
            async with db.execute("SELECT id,payload FROM recent_messages ORDER BY id") as cur:
                rows = await cur.fetchall()
            async with db.execute("SELECT ready FROM memory_control") as cur:
                dual_ready = bool((await cur.fetchone())[0])
            chains = {}
            if enabled:
                async with db.execute(
                    "SELECT lane,payload,expires FROM interaction_chains WHERE expires>?",
                    (time.time(),),
                ) as cur:
                    for lane, blob, exp in await cur.fetchall():
                        chains[lane] = {
                            **self.vault.open(f"{key}:chain:{lane}", blob),
                            "expires": exp,
                        }
            return {
                "dual_ready": dual_ready,
                "rolling_summary": self.vault.open(key, state[0])
                if enabled and state[0] and not dual_ready
                else "",
                "recent_messages": [{**self.vault.open(key, row[1]), "seq": row[0]} for row in rows]
                if enabled
                else [],
                "interaction_chains": chains,
                "epoch": state[1],
                "version": state[2],
                "retry_after": state[3],
                "history_revision": state[4],
                "enabled": enabled,
            }

    def _admin_list_summary_sync(
        self,
        message: Message,
        key: str,
        path: Path,
        now: float,
        cached_stats: tuple[int, int, int, int] | None,
    ) -> tuple[dict, tuple[int, int, int, int] | None, bool]:
        """Strictly read-only sync SQLite + Vault summary (for asyncio.to_thread)."""
        default_summary = {
            "enabled": bool(self.s.session_default_enabled),
            "dual_ready": False,
            "summary_chars": 0,
            "recent_count": 0,
            "dual_entries_count": 0,
            "dual_chars": 0,
        }
        self._check_not_symlink(path)
        if self._db_fingerprint(path) is None:
            self._evict_initialized(path, key)
            return default_summary, None, False
        uri = self._readonly_uri(path)
        try:
            conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        except sqlite3.OperationalError:
            if self._db_fingerprint(path) is None:
                self._evict_initialized(path, key)
                return default_summary, None, False
            raise
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            try:
                try:
                    row = conn.execute("SELECT identity, enabled FROM session_meta").fetchone()
                except sqlite3.OperationalError:
                    return default_summary, None, False
                if not row:
                    return default_summary, None, False
                if self.vault.open(key, row[0]) != message.session_parts(self.s.namespace):
                    raise Rejected("session_identity_mismatch")
                enabled = bool(row[1])
                try:
                    rstate = conn.execute(
                        "SELECT summary, expires, epoch, version FROM rolling_state"
                    ).fetchone()
                except sqlite3.OperationalError:
                    rstate = None
                if rstate:
                    summary_blob, summary_expires, epoch, version = (
                        rstate[0],
                        float(rstate[1] or 0.0),
                        int(rstate[2] or 0),
                        int(rstate[3] or 0),
                    )
                else:
                    summary_blob, summary_expires, epoch, version = None, 0.0, 0, 0
                has_dual = True
                try:
                    mc_row = conn.execute("SELECT ready FROM memory_control").fetchone()
                    dual_ready = bool(mc_row[0]) if mc_row else False
                except sqlite3.OperationalError:
                    dual_ready = False
                    has_dual = False

                new_cache_entry: tuple[int, int, int, int] | None = None
                cache_hit = False
                if enabled:
                    try:
                        rc_row = conn.execute(
                            "SELECT COUNT(*) FROM recent_messages WHERE expires>?",
                            (now,),
                        ).fetchone()
                        recent_count = int(rc_row[0]) if rc_row else 0
                    except sqlite3.OperationalError:
                        recent_count = 0
                    summary_chars = (
                        len(self.vault.open(key, summary_blob))
                        if summary_blob and summary_expires > now and not dual_ready
                        else 0
                    )
                    if has_dual:
                        prof_count = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM (SELECT 1 FROM member_profiles "
                                "WHERE deleted=0 AND (expires=0 OR expires>?) LIMIT ?)",
                                (now, DUAL_MAX_ENTRIES),
                            ).fetchone()[0]
                        )
                        chron_count = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM (SELECT 1 FROM chronicle_events "
                                "WHERE deleted=0 LIMIT ?)",
                                (DUAL_MAX_ENTRIES,),
                            ).fetchone()[0]
                        )
                        active_count = prof_count + chron_count
                        if active_count == 0:
                            active_chars = 0
                        elif cached_stats is not None and cached_stats[:3] == (
                            epoch,
                            version,
                            active_count,
                        ):
                            active_chars = cached_stats[3]
                            cache_hit = True
                        else:
                            active_chars = 0
                            if prof_count:
                                for uid, slot, blob in conn.execute(
                                    "SELECT member_id,slot,payload FROM member_profiles "
                                    "WHERE deleted=0 AND (expires=0 OR expires>?) LIMIT ?",
                                    (now, DUAL_MAX_ENTRIES),
                                ).fetchall():
                                    data = self.vault.open(key + f":p:{uid}:{slot}", blob)
                                    active_chars += len(str(data.get("text", "")))
                            if chron_count:
                                for ident, blob in conn.execute(
                                    "SELECT id,payload FROM chronicle_events "
                                    "WHERE deleted=0 LIMIT ?",
                                    (DUAL_MAX_ENTRIES,),
                                ).fetchall():
                                    data = self.vault.open(key + ":e:" + ident, blob)
                                    active_chars += len(str(data.get("text", "")))
                            new_cache_entry = (epoch, version, active_count, active_chars)

                        jobs = dict(
                            conn.execute(
                                "SELECT CASE WHEN status='attempted' "
                                "AND (attempted_at IS NULL OR attempted_at='' OR attempted_at<?) "
                                "THEN 'unconfirmed' ELSE status END,COUNT(*) "
                                "FROM memory_slice_jobs GROUP BY 1",
                                (dual_memory._PROCESS_STARTED_AT,),
                            ).fetchall()
                        )
                        retry_info = None
                        try:
                            retry_row = conn.execute(
                                "SELECT j.batch_id,j.flex_failures,j.retry_at,COUNT(*) "
                                "FROM memory_slice_jobs j "
                                "JOIN cold_history_slices c ON c.id=j.id "
                                "WHERE c.epoch=? AND j.status='pending' AND j.flex_failures>0 "
                                "GROUP BY j.batch_id,j.flex_failures,j.retry_at "
                                "ORDER BY j.retry_at,MIN(c.created),j.batch_id LIMIT 1",
                                (epoch,),
                            ).fetchone()
                            if retry_row:
                                retry_info = {
                                    "retry_number": retry_row[1],
                                    "next_retry_at": retry_row[2],
                                    "slices": retry_row[3],
                                }
                        except sqlite3.OperationalError as exc:
                            if "no such column" not in str(exc).lower():
                                raise
                        dual_stats = {
                            "dual_entries_count": active_count,
                            "dual_chars": active_chars,
                            "flex_retry": retry_info,
                            "archive_failed_slices": jobs.get("failed", 0),
                            "archive_unconfirmed_slices": jobs.get("unconfirmed", 0),
                        }
                    else:
                        dual_stats = {"dual_entries_count": 0, "dual_chars": 0}
                else:
                    recent_count = 0
                    summary_chars = 0
                    dual_stats = {"dual_entries_count": 0, "dual_chars": 0}
                return (
                    {
                        "enabled": enabled,
                        "dual_ready": dual_ready,
                        "summary_chars": summary_chars,
                        "recent_count": recent_count,
                        **dual_stats,
                    },
                    new_cache_entry,
                    cache_hit,
                )
            finally:
                if conn.in_transaction:
                    conn.rollback()
        finally:
            conn.close()

    async def admin_list_summary(self, message: Message) -> dict:
        """Return lightweight read-only session metadata off the event loop (no writes/folds)."""
        key, path = self.key(message), self.path(message)
        now = time.time()
        async with self.locks[int(key[:8], 16) % len(self.locks)]:
            cached_stats = self.dual._stats_cache.get(key)
            summary, new_cache_entry, cache_hit = await asyncio.to_thread(
                self._admin_list_summary_sync, message, key, path, now, cached_stats
            )
            if new_cache_entry is not None:
                self.dual._stats_cache[key] = new_cache_entry
                self.dual._stats_cache.move_to_end(key)
                while len(self.dual._stats_cache) > DUAL_MAX_ENTRIES:
                    self.dual._stats_cache.popitem(last=False)
            elif cache_hit and key in self.dual._stats_cache:
                self.dual._stats_cache.move_to_end(key)
        if summary.get("enabled") and self.dual.is_remote:
            remote_stats = await self.dual.stats(message)
            summary = {
                **summary,
                "dual_ready": bool(remote_stats.get("ready", summary.get("dual_ready", False))),
                "dual_entries_count": remote_stats.get("dual_entries_count", 0),
                "dual_chars": remote_stats.get("dual_chars", 0),
                "flex_retry": remote_stats.get("flex_retry"),
                "archive_failed_slices": remote_stats.get("archive_failed_slices", 0),
                "archive_unconfirmed_slices": remote_stats.get("archive_unconfirmed_slices", 0),
            }
        return summary

    async def remember(self, message: Message, user: str, assistant: str, *, expected_epoch=None):
        async with self.database(message) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                epoch = (await cur.fetchone())[0]
            if expected_epoch is not None and epoch != expected_epoch:
                return False
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                if not (await cur.fetchone())[0]:
                    return True
            # Images, URLs of QQ CDN attachments, authors and identities are not persisted here.
            speaker = (
                "BOISER"
                if is_persona_owner(message, self.s)
                else "成员-" + self.store.subject(message)[:8]
            )
            for role, text in [("user", user), ("assistant", assistant)]:
                await db.execute(
                    "INSERT INTO recent_messages(payload,expires) VALUES (?,?)",
                    (
                        self.vault.seal(
                            key,
                            {
                                "role": role,
                                "text": text,
                                "speaker": speaker if role == "user" else "哈基米",
                                "created_at": time.time(),
                            },
                        ),
                        time.time() + self.s.memory_ttl_seconds,
                    ),
                )
            if self.s.prefix_history_enabled:
                await self._fold_history(db, key, message)
            else:
                await db.execute(
                    "DELETE FROM recent_messages WHERE id NOT IN (SELECT id "
                    "FROM recent_messages ORDER BY id DESC LIMIT ?)",
                    (
                        max(
                            self.s.session_turns * 2,
                            self.store.runtime.compression.window(message.kind).hard_limit,
                        ),
                    ),
                )
            return True

    async def receive(self, message, *, expected_epoch=None):
        """Persist untrusted incoming data before debounce/LLM, outside trusted hot history."""
        async with self.database(message) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                epoch = (await cur.fetchone())[0]
            if expected_epoch is not None and epoch != expected_epoch:
                return None
            event = self.store.event_key(message)
            await db.execute(
                "INSERT INTO received_messages VALUES (?,?,?,?,'received') "
                "ON CONFLICT(event) DO UPDATE SET payload=excluded.payload",
                (
                    event,
                    self.vault.seal(key + ":incoming:" + event, message.model_dump()),
                    time.time(),
                    time.time() + min(self.s.memory_ttl_seconds, 86400),
                ),
            )
            await db.execute("DELETE FROM received_messages WHERE expires<?", (time.time(),))
            await db.execute(
                "DELETE FROM received_messages WHERE event NOT IN "
                "(SELECT event FROM received_messages ORDER BY received DESC,rowid DESC LIMIT 200)"
            )
            return epoch

    @staticmethod
    def _text_receipt(target: Message, receipt_id: str, text: str, created_at: float) -> Message:
        # The destination supplies the conversation, never the content of the bot's reply.
        return Message(
            platform=target.platform,
            bot_id=target.bot_id,
            kind=target.kind,
            conversation_id=target.conversation_id,
            group_name=target.group_name,
            event_id=receipt_id,
            user_id=target.bot_id,
            sender_nickname="吉米奈喵",
            text=text[:8000],
            command_text="",
            addressed=False,
            created_at=created_at,
            context_expanded=True,
        )

    async def lookup_received(self, message, reply_id):
        # Reference identifiers cannot select another session's physical database.
        path = self.path(message)
        self._check_not_symlink(path)
        if not path.exists():
            return None
        reference = message.model_copy(update={"event_id": str(reply_id)})
        event = self.store.event_key(reference)
        try:
            async with self.database(message, preserve_history=True, readonly=True) as (db, key):
                async with db.execute(
                    "SELECT payload,state FROM received_messages WHERE event=? AND expires>?",
                    (event, time.time()),
                ) as cur:
                    row = await cur.fetchone()
                if not row:
                    return None
                found = Message.model_validate(self.vault.open(key + ":incoming:" + event, row[0]))
                # Older local acknowledgements inherited files and links from the request.
                # Only normalize our own cached text receipts, never protocol get_msg results.
                if (
                    row[1] == "screened"
                    and found.user_id == message.bot_id
                    and found.context_expanded
                    and found.command_text == ""
                    and not found.reply_ids
                    and (found.files or found.video_ids or found.short_urls or found.card_urls)
                ):
                    return self._text_receipt(found, found.event_id, found.text, found.created_at)
                return found
        except FileNotFoundError:
            return None

    async def receive_outgoing(
        self, target, receipt_id, text, *, expected_epoch, on_confirmed=None
    ):
        """Cache an acknowledged bot message in the target DB, not the bot's private DB."""
        sent = self._text_receipt(target, str(receipt_id), text, time.time())
        event = self.store.event_key(sent)
        async with self.database(target) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                if (await cur.fetchone())[0] != expected_epoch:
                    return False
            await db.execute(
                "INSERT OR IGNORE INTO received_messages VALUES (?,?,?,?,'screened')",
                (
                    event,
                    self.vault.seal(key + ":incoming:" + event, sent.model_dump()),
                    time.time(),
                    time.time() + min(self.s.memory_ttl_seconds, 86400),
                ),
            )
            # Keep ancillary receipt/context writes under the same session lock as reset.
            # The callback must not re-enter this SessionManager's database methods.
            if on_confirmed is not None:
                await on_confirmed()
            return True

    async def admit_history(
        self,
        message,
        members,
        *,
        expected_epoch,
        audio_durations: dict[str, list[float]] | None = None,
    ):
        """Only screened originals may move from the receipt journal into model history."""
        async with self.database(message) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                if (await cur.fetchone())[0] != expected_epoch:
                    return False
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                enabled = (await cur.fetchone())[0]
            for member in members:
                if self.key(member) != key:
                    raise Rejected("session_identity_mismatch")
                event = self.store.event_key(member)
                async with db.execute(
                    "SELECT state FROM received_messages WHERE event=?", (event,)
                ) as cur:
                    old = await cur.fetchone()
                if old and old[0] == "screened":
                    continue
                if enabled:
                    text = member.text
                    if member.images:
                        text += " [附图]"
                    durs = (audio_durations or {}).get(member.event_id)
                    if durs:
                        text = apply_audio_memory_tags(text, durs)
                    # The 200-entry receipt journal may turn over long before
                    # this history row expires. Keep references with that row,
                    # separate from the content read by models and mirrors.
                    sources = (
                        self.vault.seal(key + ":quotes:" + event, member.quoted_event_ids)
                        if "\n[引用 " in text
                        else None
                    )
                    await db.execute(
                        "INSERT INTO recent_messages(payload,expires,quote_sources) VALUES (?,?,?)",
                        (
                            self.vault.seal(
                                key,
                                {
                                    "role": "user",
                                    "text": text,
                                    "speaker": member.sender_nickname or "群友",
                                    "user_id": member.user_id,
                                    "event_id": member.event_id,
                                    "created_at": member.created_at or time.time(),
                                },
                            ),
                            time.time() + self.s.memory_ttl_seconds,
                            sources,
                        ),
                    )
                await db.execute(
                    "UPDATE received_messages SET state='screened' WHERE event=?", (event,)
                )
            if self.s.prefix_history_enabled:
                await self._fold_history(db, key, message)
            else:
                trimmed = await db.execute(
                    "DELETE FROM recent_messages WHERE id NOT IN (SELECT id FROM recent_messages "
                    "ORDER BY id DESC LIMIT ?)",
                    (self.store.runtime.compression.window(message.kind).hard_limit,),
                )
                if trimmed.rowcount:
                    await db.execute("UPDATE rolling_state SET trim_version=trim_version+1")
                    await db.execute("DELETE FROM interaction_chains")
            return True

    async def annotate_audio_gist(
        self,
        message: Message,
        event_ids: list[str],
        gist: str,
        *,
        fallback_event_id: str | None = None,
        durations: dict[str, list[float]] | None = None,
        expected_epoch: int,
    ) -> bool:
        """Annotate a screened audio turn in recent_messages with '[语音 Ns: <gist>]'.

        Matches audio-carrying primary `event_ids` first so a follow-up plain-text message in a
        debounced batch is never mislabeled; falls back to `fallback_event_id` only when none of
        the primary audio events exist in `recent_messages` (e.g., nearby/quoted audio).
        """
        cleaned = " ".join(str(gist or "").split())[:MAX_AUDIO_GIST_CHARS].strip()
        primary_ids = [str(eid) for eid in (event_ids or ()) if eid]
        fallback_id = str(fallback_event_id or "").strip() or None
        if not cleaned or (not primary_ids and not fallback_id):
            return False
        primary_set = set(primary_ids)
        dur_map = durations or {}
        fallback_durs = [d for ds in dur_map.values() for d in ds]
        async with self.database(message, preserve_history=True) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                if (await cur.fetchone())[0] != expected_epoch:
                    return False
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                if not (await cur.fetchone())[0]:
                    return False
            async with db.execute("SELECT id,payload FROM recent_messages ORDER BY id DESC") as cur:
                rows = await cur.fetchall()
            decoded: list[tuple[int, dict]] = []
            for row_id, blob in rows:
                item = self.vault.open(key, blob)
                if item.get("role") != "user":
                    continue
                eid = str(item.get("event_id") or "")
                if eid in primary_set:
                    row_durs = dur_map.get(eid)
                    item["text"] = apply_audio_memory_tags(
                        str(item.get("text", "")), row_durs, gist=cleaned
                    )
                    await db.execute(
                        "UPDATE recent_messages SET payload=? WHERE id=?",
                        (self.vault.seal(key, item), row_id),
                    )
                    return True
                decoded.append((row_id, item))
            if fallback_id:
                for row_id, item in decoded:
                    if str(item.get("event_id") or "") == fallback_id:
                        row_durs = dur_map.get(fallback_id) or fallback_durs
                        item["text"] = apply_audio_memory_tags(
                            str(item.get("text", "")), row_durs, gist=cleaned
                        )
                        await db.execute(
                            "UPDATE recent_messages SET payload=? WHERE id=?",
                            (self.vault.seal(key, item), row_id),
                        )
                        return True
        return False

    async def reply(self, message, text, receipt_id, *, expected_epoch):
        """Append an assistant turn once, without duplicating already stored user messages."""
        async with self.database(message) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                if (await cur.fetchone())[0] != expected_epoch:
                    return False
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                if not (await cur.fetchone())[0]:
                    return True
            async with db.execute(
                "SELECT 1 FROM outgoing_receipts WHERE id=?", (receipt_id,)
            ) as cur:
                if await cur.fetchone():
                    return True
            await db.execute(
                "INSERT INTO recent_messages(payload,expires) VALUES (?,?)",
                (
                    self.vault.seal(
                        key,
                        {
                            "role": "assistant",
                            "text": text,
                            "speaker": "吉米奈喵",
                            "created_at": time.time(),
                        },
                    ),
                    time.time() + self.s.memory_ttl_seconds,
                ),
            )
            await db.execute(
                "INSERT INTO outgoing_receipts VALUES (?,?)", (receipt_id, time.time() + 9 * 86400)
            )
            await db.execute("DELETE FROM outgoing_receipts WHERE expires<?", (time.time(),))
            await self._fold_history(db, key, message)
            return True

    async def reply_batch(self, message, reply_id, acknowledgements, *, expected_epoch):
        """One SQLite commit for all verified bubbles and the append-only visual note."""
        async with self.database(message) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                if (await cur.fetchone())[0] != expected_epoch:
                    return False
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                if not (await cur.fetchone())[0]:
                    return True

            async def append(receipt, body):
                cursor = await db.execute(
                    "INSERT OR IGNORE INTO outgoing_receipts VALUES (?,?)",
                    (receipt, time.time() + 9 * 86400),
                )
                if cursor.rowcount:
                    await db.execute(
                        "INSERT INTO recent_messages(payload,expires) VALUES (?,?)",
                        (
                            self.vault.seal(
                                key,
                                {
                                    "role": "assistant",
                                    "text": body,
                                    "speaker": "吉米奈喵",
                                    "created_at": time.time(),
                                    "reply_id": reply_id,
                                },
                            ),
                            time.time() + self.s.memory_ttl_seconds,
                        ),
                    )

            for item in acknowledgements:
                await append(reply_id + ":ack:" + item["message_id"], item["text"])
            digest = next((v["digest"] for v in acknowledgements if v.get("digest")), None)
            if digest:
                await append(
                    reply_id + ":image-digest",
                    "[附图摘要，消息"
                    + message.event_id
                    + "："
                    + digest[:MAX_IMAGE_DIGEST_CHARS]
                    + "]",
                )
            await db.execute("DELETE FROM outgoing_receipts WHERE expires<?", (time.time(),))
            await self._fold_history(db, key, message)
            return True

    async def clear(self, message: Message, *, enabled: bool | None = None):
        hot = getattr(self.store.runtime, "hot_ring", None)
        if hot is not None:
            hot.clear(message)
        async with self.database(message) as (db, _):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                epoch = (await cur.fetchone())[0] + 1
            # The main tombstone commits first, before ANY local deletion; failed
            # resets fail closed.
            await PublicMemory(self.store).clear_group(message, epoch=epoch)
            await self.store.cancel_session_replies(message)
            for table in (
                "member_profiles",
                "chronicle_events",
                "memory_slice_jobs",
                "cold_history_slices",
                "memory_covered",
                "outgoing_receipts",
            ):
                await db.execute("DELETE FROM " + table)
            await db.execute(
                "UPDATE memory_control SET "
                "ready=0,mirror_enabled=0,mirror_payload=NULL,last_nightly=NULL"
            )
            session_key = self.key(message)
            self.dual.index.discard(session_key)
            self.dual._stats_cache.pop(session_key, None)
            self.dual.dirty_sessions.discard(session_key)
            self.dual.deferred_until.pop(session_key, None)
            await db.execute("DELETE FROM turns")
            await db.execute("DELETE FROM recent_messages")
            await db.execute("DELETE FROM received_messages")
            await db.execute("DELETE FROM history_folds")
            await db.execute("DELETE FROM interaction_chains")
            await db.execute(
                "UPDATE rolling_state SET "
                "summary=NULL,expires=0,epoch=epoch+1,version=version+1,attempt=NULL,retry_after=0"
            )
            if enabled is not None:
                await db.execute("UPDATE session_meta SET enabled=?", (int(enabled),))
        # Remove old private data too; it must not survive an explicit erasure request.
        if message.kind == "private":
            await self.store.set_memory(self.store.scope(message), False)
        await self.store.runtime.filters.clear_group(message)
        await self.store.groups.clear_recent(message)
        await self.store.cancel_session_replies(message)
        if self._world_client is not None:
            await PublicMemory(self.store, world_client=self._world_client).clear_group_remote(
                message, epoch=epoch
            )
        if self.dual.is_remote:
            await self.dual.clear_remote(message, epoch=epoch)
            if enabled is not None:
                await self.dual.set_enabled_remote(message, enabled)

    async def remember_assistant(self, message, text, receipt_id, *, expected_epoch):
        if message.kind != "private" or not is_persona_owner(message, self.s):
            raise Rejected("owner_dm_target_forbidden")
        async with self.database(message) as (db, key):
            async with db.execute("SELECT epoch FROM rolling_state") as cur:
                if (await cur.fetchone())[0] != expected_epoch:
                    return False
            async with db.execute(
                "SELECT 1 FROM outgoing_receipts WHERE id=?", (receipt_id,)
            ) as cur:
                if await cur.fetchone():
                    return True
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                if not (await cur.fetchone())[0]:
                    return False
            await db.execute(
                "INSERT INTO recent_messages(payload,expires) VALUES (?,?)",
                (
                    self.vault.seal(
                        key,
                        {
                            "role": "assistant",
                            "text": text,
                            "speaker": "哈基米",
                            "created_at": time.time(),
                        },
                    ),
                    time.time() + self.s.memory_ttl_seconds,
                ),
            )
            await db.execute(
                "INSERT INTO outgoing_receipts VALUES (?,?)", (receipt_id, time.time() + 9 * 86400)
            )
            await db.execute("DELETE FROM outgoing_receipts WHERE expires<?", (time.time(),))
            if self.s.prefix_history_enabled:
                await self._fold_history(db, key, message)
            else:
                trimmed = await db.execute(
                    "DELETE FROM recent_messages WHERE id NOT IN "
                    "(SELECT id FROM recent_messages ORDER BY id DESC LIMIT ?)",
                    (
                        max(
                            self.s.session_turns * 2,
                            self.store.runtime.compression.private.hard_limit,
                        ),
                    ),
                )
                if trimmed.rowcount:
                    await db.execute("UPDATE rolling_state SET trim_version=trim_version+1")
                    await db.execute("DELETE FROM interaction_chains")
            return True

    async def enable(self, message: Message):
        async with self.database(message) as (db, _):
            await db.execute("UPDATE session_meta SET enabled=1")
        if self.dual.is_remote:
            await self.dual.set_enabled_remote(message, True)

    async def edit_summary(self, message, summary, expected_version):
        if len(summary) > 800:
            raise Rejected("summary_too_long")
        async with self.database(message) as (db, key):
            async with db.execute("SELECT ready FROM memory_control") as ready_cursor:
                if (await ready_cursor.fetchone())[0]:
                    raise Rejected("legacy_summary_retired")
            cur = await db.execute(
                "UPDATE rolling_state SET "
                "summary=?,expires=?,epoch=epoch+1,version=version+1,"
                "attempt=NULL,retry_after=0 WHERE version=?",
                (
                    self.vault.seal(key, summary),
                    time.time() + self.s.summary_ttl_seconds,
                    expected_version,
                ),
            )
            if cur.rowcount != 1:
                raise Rejected("session_changed")
            await db.execute("DELETE FROM history_folds")
            await db.execute("DELETE FROM interaction_chains")
        await self.store.cancel_session_replies(message)

    async def _fold_history(self, db, key, message):
        if not self.s.prefix_history_enabled:
            return
        async with db.execute("SELECT id,payload FROM recent_messages ORDER BY id") as cur:
            rows = await cur.fetchall()
        texts = [{**self.vault.open(key, r[1]), "seq": r[0]} for r in rows]
        self_id = message.bot_id or self.s.onebot_self_id
        rendered = history_lines(
            texts,
            self_id,
            timezone_name=self.s.bot_timezone,
            platform=message.platform,
        )
        high_tokens = (
            self.store.runtime.compression.history_high_tokens
            if self.store.runtime.compression_overridden
            else self.s.history_high_tokens
        )
        if len(rows) < 2 or (
            estimate_tokens(rendered) < high_tokens
            and len(rendered.encode()) <= self.s.history_max_bytes
        ):
            return
        # One atomic step, never a one-message sliding window. Payload is durably
        # encrypted before removal, so a restart cannot lose the compression hand-off.
        target, running, half = estimate_tokens(rendered) / 2, 0, 0
        for entry in texts[:-1]:
            running += estimate_tokens(
                history_lines(
                    [entry],
                    self_id,
                    timezone_name=self.s.bot_timezone,
                    platform=message.platform,
                )
            )
            half += 1
            if running >= target:
                break
        async with db.execute("SELECT epoch FROM rolling_state") as cur:
            epoch = (await cur.fetchone())[0]
        fold_cursor = await db.execute(
            "INSERT INTO history_folds(payload,epoch,expires) VALUES (?,?,?)",
            (
                self.vault.seal(key + ":fold", texts[:half]),
                epoch,
                time.time() + self.s.summary_ttl_seconds,
            ),
        )
        await self.dual.append_slice(
            db, key, texts[:half], epoch, "fold", ident="legacy-" + str(fold_cursor.lastrowid)
        )
        await db.execute("DELETE FROM recent_messages WHERE id<=?", (rows[half - 1][0],))
        await db.execute("UPDATE rolling_state SET trim_version=trim_version+1")
        await db.execute("DELETE FROM interaction_chains")
        # Bounded offline backlog; uncompressed tails never become trusted instructions.
        await db.execute(
            "DELETE FROM history_folds WHERE id NOT IN "
            "(SELECT id FROM history_folds ORDER BY id DESC LIMIT 16)"
        )

    async def compression_snapshot(self, message, *, force=False):
        async with self.database(message) as (db, key):
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                if not (await cur.fetchone())[0]:
                    return None
            async with db.execute(
                "SELECT summary,epoch,version,attempt,retry_after FROM rolling_state"
            ) as cur:
                state = await cur.fetchone()
            if self.s.prefix_history_enabled:
                async with db.execute(
                    "SELECT id,payload FROM history_folds WHERE attempted=0 AND epoch=? "
                    "ORDER BY id LIMIT 1",
                    (state[1],),
                ) as cur:
                    fold = await cur.fetchone()
                if fold and self.store.runtime.compression.enabled:
                    await db.execute("UPDATE history_folds SET attempted=1 WHERE id=?", (fold[0],))
                    texts = self.vault.open(key + ":fold", fold[1])
                    return {
                        "old_summary": self.vault.open(key, state[0]) if state[0] else "",
                        "messages": texts,
                        "ids": [t["seq"] for t in texts],
                        "epoch": state[1],
                        "version": state[2],
                        "fold_id": fold[0],
                        "force": force,
                    }
                if not force:
                    return None
            async with db.execute("SELECT id,payload FROM recent_messages ORDER BY id") as cur:
                rows = await cur.fetchall()
            texts = [self.vault.open(key, row[1]) for row in rows]
            config = self.store.runtime.compression
            policy = config.window(message.kind)
            if len(rows) <= policy.keep or (
                not force
                and (
                    not config.enabled
                    or not policy.due(len(rows), sum(len(x["text"]) for x in texts))
                )
            ):
                return None
            if state[4] > time.time():
                return None
            ids = [row[0] for row in rows[: -policy.keep]]
            digest = self.vault.digest("compress", key, state[1], state[2], ids)
            if state[3] == digest:
                return None  # Ambiguous paid attempts never replay unchanged input.
            await db.execute(
                "UPDATE rolling_state SET attempt=?,retry_after=?", (digest, time.time() + 600)
            )
            return {
                "old_summary": self.vault.open(key, state[0]) if state[0] else "",
                "messages": texts[: -policy.keep],
                "attempt_id": digest,
                "ids": ids,
                "epoch": state[1],
                "version": state[2],
                "policy": policy.model_dump(),
                "force": force,
            }

    async def commit_compression(self, message, snapshot, summary):
        if len(summary) > 800:
            raise Rejected("summary_too_long")
        async with self.store.runtime.compression_lock, self.database(message) as (db, key):
            async with db.execute("SELECT epoch,version FROM rolling_state") as cur:
                state = await cur.fetchone()
            if "fold_id" in snapshot:
                async with db.execute(
                    "SELECT 1 FROM history_folds WHERE id=? AND epoch=?",
                    (snapshot["fold_id"], snapshot["epoch"]),
                ) as cur:
                    exists = await cur.fetchone()
                if (
                    state != (snapshot["epoch"], snapshot["version"])
                    or not exists
                    or not self.store.runtime.compression.enabled
                ):
                    return False
                await db.execute(
                    "UPDATE rolling_state SET summary=?,expires=?,version=version+1,retry_after=0",
                    (self.vault.seal(key, summary), time.time() + self.s.summary_ttl_seconds),
                )
                await db.execute("DELETE FROM history_folds WHERE id=?", (snapshot["fold_id"],))
                await db.execute("DELETE FROM interaction_chains")
                return True
            async with db.execute(
                "SELECT id FROM recent_messages WHERE id<=? ORDER BY id", (snapshot["ids"][-1],)
            ) as cur:
                ids = [row[0] for row in await cur.fetchall()]
            config = self.store.runtime.compression
            if (
                state != (snapshot["epoch"], snapshot["version"])
                or ids != snapshot["ids"]
                or config.window(message.kind).model_dump() != snapshot["policy"]
                or (not snapshot["force"] and not config.enabled)
            ):
                return False
            await db.execute(
                "UPDATE rolling_state SET summary=?,expires=?,version=version+1,retry_after=0",
                (self.vault.seal(key, summary), time.time() + self.s.summary_ttl_seconds),
            )
            await db.execute("DELETE FROM recent_messages WHERE id<=?", (snapshot["ids"][-1],))
            await db.execute("UPDATE rolling_state SET trim_version=trim_version+1")
            await db.execute("DELETE FROM interaction_chains")
            return True

    async def commit_chain(
        self,
        message: Message,
        *,
        lane: str,
        interaction_id: str,
        expected_epoch: int,
        trim_version: int,
        system_digest: str,
        covered_seq: int,
        source_ids: list[str] | None = None,
        reply_id: str | None = None,
        turns: int = 1,
        context_digests: dict[str, str] | None = None,
        seen_nearby: list[str] | None = None,
        chain_tokens: int = 0,
        chain_media_tokens: int = 0,
    ) -> bool:
        if not interaction_id or not self.s.interaction_store_enabled:
            return False
        owned_events = set(source_ids or ())
        async with self.database(message) as (db, key):
            async with db.execute("SELECT enabled FROM session_meta") as cur:
                if not (await cur.fetchone())[0]:
                    return False
            async with db.execute("SELECT epoch,trim_version FROM rolling_state") as cur:
                epoch, current_trim = await cur.fetchone()
            if (epoch, current_trim) != (expected_epoch, trim_version):
                return False
            final_covered_seq = int(covered_seq)
            async with db.execute(
                "SELECT id,payload FROM recent_messages WHERE id>? ORDER BY id",
                (final_covered_seq,),
            ) as cur:
                for row_id, blob in await cur.fetchall():
                    item = self.vault.open(key, blob)
                    if (item.get("event_id") and item.get("event_id") in owned_events) or (
                        reply_id and item.get("reply_id") == reply_id
                    ):
                        final_covered_seq = row_id
                    else:
                        break
            ttl = min(self.s.interaction_chain_ttl_seconds, self.s.memory_ttl_seconds)
            expires = time.time() + ttl
            chain_payload = {
                "interaction_id": interaction_id,
                "epoch": expected_epoch,
                "trim_version": trim_version,
                "system_digest": system_digest,
                "covered_seq": final_covered_seq,
                "turns": int(turns),
                "context_digests": dict(context_digests or {}),
                "seen_nearby": list(seen_nearby or [])[:16],
            }
            if (
                isinstance(chain_tokens, int)
                and not isinstance(chain_tokens, bool)
                and chain_tokens > 0
            ):
                chain_payload["chain_tokens"] = chain_tokens
            if (
                isinstance(chain_media_tokens, int)
                and not isinstance(chain_media_tokens, bool)
                and chain_media_tokens > 0
            ):
                chain_payload["chain_media_tokens"] = chain_media_tokens
            await db.execute(
                "INSERT OR REPLACE INTO interaction_chains(lane,payload,expires) VALUES (?,?,?)",
                (
                    lane,
                    self.vault.seal(f"{key}:chain:{lane}", chain_payload),
                    expires,
                ),
            )
            return True

    async def invalidate_chains(
        self, message: Message, *, recalled_event_id: str | None = None
    ) -> set[int]:
        """Return changed history sequences so in-flight turns cannot use stale excerpts."""
        changed: set[int] = set()
        if not self.path(message).exists():
            return changed
        async with self.database(message) as (db, key):
            await db.execute("DELETE FROM interaction_chains")
            if recalled_event_id:
                async with db.execute(
                    "SELECT id,payload,quote_sources FROM recent_messages"
                ) as cur:
                    rows = await cur.fetchall()
                to_delete = []
                updates = []
                for row_id, blob, sources in rows:
                    item = self.vault.open(key, blob)
                    event_id = item.get("event_id")
                    if event_id == recalled_event_id:
                        to_delete.append(row_id)
                    elif (
                        event_id
                        and item.get("role") == "user"
                        and (match := _QUOTE_START.search(item.get("text", "")))
                    ):
                        if sources is not None:
                            event = self.store.event_key(
                                message.model_copy(update={"event_id": event_id})
                            )
                            if recalled_event_id not in self.vault.open(
                                key + ":quotes:" + event, sources
                            ):
                                continue
                        # Old rows have no verifiable sources. Keep the author's
                        # direct text (and any outer image tag), dropping only the expanded block.
                        had_image_tag = item["text"].endswith(" [附图]")
                        kept = item["text"][: match.start()]
                        if had_image_tag and not kept.endswith(" [附图]"):
                            kept += " [附图]"
                        item["text"] = kept
                        updates.append((self.vault.seal(key, item), row_id))
                        changed.add(row_id)
                if updates:
                    await db.executemany(
                        "UPDATE recent_messages SET payload=?,quote_sources=NULL WHERE id=?",
                        updates,
                    )
                if to_delete:
                    changed.update(to_delete)
                    placeholders = ",".join("?" for _ in to_delete)
                    await db.execute(
                        f"DELETE FROM recent_messages WHERE id IN ({placeholders})",
                        tuple(to_delete),
                    )
                if changed:
                    await db.execute("UPDATE rolling_state SET trim_version=trim_version+1")
        return changed

    async def index_existing(self):
        for path in self.root.glob("*/*.sqlite3"):
            if path.is_symlink() or len(path.stem) != 64:
                continue
            async with aiosqlite.connect(path) as db:
                async with db.execute("SELECT identity FROM session_meta") as cur:
                    row = await cur.fetchone()
            if row:
                ns, platform, bot, kind, conv = self.vault.open(path.stem, row[0])
                if ns != self.s.namespace:
                    continue
                msg = Message(
                    platform=platform,
                    bot_id=bot,
                    kind=kind,
                    conversation_id=conv,
                    user_id=conv if kind == "private" else "0",
                    event_id="index",
                    text="",
                    addressed=True,
                    created_at=time.time(),
                )
                if self.key(msg) != path.stem:
                    raise Rejected("session_identity_mismatch")
                await self.store.runtime.register(msg)

    async def prune(self):
        for cached_path in list(self._initialized_paths):
            if not cached_path.is_file() or cached_path.is_symlink():
                self._evict_initialized(cached_path, cached_path.stem)
        self._file_count = None
        now = time.time()
        if self.s.prefix_history_enabled:
            # The same transactional expiry path preserves a cold slice before pruning.
            for _, message in await self.store.runtime.sessions():
                path = self.path(message)
                key = self.key(message)
                if path.is_symlink() or not path.is_file():
                    self._evict_initialized(path, key)
                    continue
                fp = self._is_initialized_file(path, key)
                cached = self._expiry_cache.get(key) if fp is not None else None
                maint_cached = self._maintenance_cache.get(key) if fp is not None else None
                cache_clean = (
                    fp is not None
                    and cached is not None
                    and cached[2] == fp
                    and (cached[0] is None or now < cached[0])
                )
                maint_clean = (
                    fp is not None
                    and maint_cached is not None
                    and maint_cached[1] == fp
                    and (maint_cached[0] is None or now < maint_cached[0])
                )
                if cache_clean and maint_clean:
                    continue
                async with self.database(message, checkpoint=True) as (db, sess_key):
                    await db.execute("DELETE FROM outgoing_receipts WHERE expires<=?", (now,))
                    await db.execute("DELETE FROM received_messages WHERE expires<=?", (now,))
                    await self.dual.prune_in_db(db, sess_key, now)
            return
        # Expiry erasure also applies to sessions that receive no further messages.
        for path in self.root.glob("*/*.sqlite3"):
            if path.is_symlink() or len(path.stem) != 64:
                continue
            key = path.stem
            fp = self._is_initialized_file(path, key)
            cached = self._expiry_cache.get(key) if fp is not None else None
            maint_cached = self._maintenance_cache.get(key) if fp is not None else None
            cache_clean = (
                fp is not None
                and cached is not None
                and cached[2] == fp
                and (cached[0] is None or now < cached[0])
            )
            maint_clean = (
                fp is not None
                and maint_cached is not None
                and maint_cached[1] == fp
                and (maint_cached[0] is None or now < maint_cached[0])
            )
            if cache_clean and maint_clean:
                continue
            async with self.locks[int(key[:8], 16) % len(self.locks)]:
                async with aiosqlite.connect(path) as db:
                    await db.execute("PRAGMA secure_delete=ON")
                    async with db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ) as cur:
                        tables = {row[0] for row in await cur.fetchall()}
                    if "turns" in tables:
                        await db.execute("DELETE FROM turns WHERE expires<=?", (now,))
                    if "outgoing_receipts" in tables:
                        await db.execute("DELETE FROM outgoing_receipts WHERE expires<=?", (now,))
                    if "received_messages" in tables:
                        await db.execute("DELETE FROM received_messages WHERE expires<=?", (now,))
                    if "rolling_state" in tables:
                        deleted = await db.execute(
                            "DELETE FROM recent_messages WHERE expires<=?", (now,)
                        )
                        if deleted.rowcount:
                            await db.execute("UPDATE rolling_state SET trim_version=trim_version+1")
                        await db.execute(
                            "UPDATE rolling_state SET "
                            "summary=NULL,version=version+1 "
                            "WHERE summary IS NOT NULL AND expires<=?",
                            (now,),
                        )
                        if "interaction_chains" in tables:
                            if deleted.rowcount:
                                await db.execute("DELETE FROM interaction_chains")
                            else:
                                await db.execute(
                                    "DELETE FROM interaction_chains WHERE expires<=?",
                                    (now,),
                                )
                    if {
                        "cold_history_slices",
                        "memory_slice_jobs",
                        "member_profiles",
                        "chronicle_events",
                        "history_folds",
                    }.issubset(tables):
                        await self.dual.prune_in_db(db, key, now)
                    await db.commit()
                    await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._expiry_cache.pop(key, None)
                self._maintenance_cache.pop(key, None)
