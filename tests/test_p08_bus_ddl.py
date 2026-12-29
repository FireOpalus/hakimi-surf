"""Wave 2 P0-8 tests: plugin_bus Bilibili decoupling, canonical DDL owners, and sqlite_ddl."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from hakimi.bili_bridge import (
    _BILI_PRIVATE_HANDLE_MAX_COMMITS,
    _BILI_PRIVATE_HANDLE_TTL_SECONDS,
    _BILI_PRIVATE_SHARE_PRIORITY_SECONDS,
    _MAX_BILI_PRIVATE_HANDLES,
    BILI_PRIVATE_TOPICS_SCHEMA,
    build_bili_domain_hook,
    ensure_bili_private_tables,
)
from hakimi.budget_policy import PATROL_LANE
from hakimi.modules.bili_watcher import SCHEMA as BILI_WATCHER_SCHEMA
from hakimi.plugin_bus import (
    PLUGIN_KV_STATE_DDL,
    DomainFrameSpec,
    DomainHook,
    PluginBus,
    StateFallbackOutcome,
    StateFallbackProvider,
    ensure_plugin_kv_state_table,
    get_default_domain_hooks,
)
from hakimi.plugin_kernel import PluginKernel
from hakimi.runtime_state import ADMIN_CONFIG_DDL
from hakimi.service import Service
from hakimi.sqlite_ddl import exec_ddl_statements, split_ddl_statements
from hakimi.store import Store
from tests.fakes import FakeBili, FakeGateway, FakeSender

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"


class _FakeWSSocket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed_codes: list[int] = []
        self._sent_event = asyncio.Event()

    async def push(self, frame: dict[str, Any]) -> None:
        await self.incoming.put(json.dumps(frame, ensure_ascii=False))

    async def receive(self) -> str:
        item = await self.incoming.get()
        if item is None:
            raise RuntimeError("eof")
        return item

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))
        self._sent_event.set()

    async def close(self, code: int = 1000) -> None:
        self.closed_codes.append(code)
        await self.incoming.put(None)

    async def recv_until(
        self, predicate: Any, *, wait_seconds: float = 2.0
    ) -> list[dict[str, Any]]:
        deadline = asyncio.get_running_loop().time() + wait_seconds
        idx = 0
        while True:
            while idx < len(self.sent):
                msg = self.sent[idx]
                idx += 1
                if predicate(msg):
                    return self.sent[:idx]
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                raise TimeoutError(f"timed out waiting for frame; sent={self.sent!r}")
            self._sent_event.clear()
            await asyncio.wait_for(self._sent_event.wait(), rem)


# ---------------------------------------------------------------------------
# 1. PluginBus Bilibili decoupling hygiene (AST + grep)
# ---------------------------------------------------------------------------


def test_plugin_bus_has_zero_bilibili_hardcoding_or_sql() -> None:
    domain_bridge_path = SRC_ROOT / "hakimi" / "plugin_bus" / "domain_bridge.py"
    bus_path = SRC_ROOT / "hakimi" / "plugin_bus" / "bus.py"

    forbidden_tokens = (
        "bilibili_surf",
        "bili.",
        "bili_served_private_topics",
        "bili_private_share_priority",
        "bili_credentials",
        "bili_account_state",
        "bili_device_state",
        "bili_watched_history",
        "bili_actions",
        "bili_patrol_runs",
        "bili_video_watched",
        "bili_reading",
        "bili_account",
        "_load_bili_state_fallback",
        "_handle_bili_memory_preferences",
        "_handle_bili_private_topic_commit",
        "_ensure_bili_private_tables",
        "_next_bili_private_topic",
        "_bili_private_handles",
    )

    for path in (domain_bridge_path, bus_path):
        src = path.read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in src, f"{path.name} still contains Bilibili token {token!r}"

        # AST check: no string constants mentioning bili. or Bilibili tables.
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                low = node.value.lower()
                assert "bilibili" not in low, f"{path.name}:{node.lineno} string mentions bilibili"
                assert not re.search(r"\bbili[._-]", low), (
                    f"{path.name}:{node.lineno} string literal has bili hardcoding: {node.value!r}"
                )
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                assert "bili" not in node.name.lower(), (
                    f"{path.name}:{node.lineno} defines Bilibili-specific function {node.name}"
                )

    # bus.py must have zero 'bili' substring anywhere (excluding words like capability/visibility).
    bus_src = bus_path.read_text(encoding="utf-8")
    for lineno, line in enumerate(bus_src.splitlines(), 1):
        cleaned = re.sub(r"(?i)(?:cap|vis|avail|elig|reli|st)abilit(?:y|ies)", "", line)
        assert "bili" not in cleaned.lower(), f"bus.py:{lineno} mentions bili: {line.strip()}"

    # Verify Bilibili constants & default hook live cleanly in bili_bridge.
    assert _BILI_PRIVATE_HANDLE_TTL_SECONDS == 1800.0
    assert _BILI_PRIVATE_HANDLE_MAX_COMMITS == 2
    assert _BILI_PRIVATE_SHARE_PRIORITY_SECONDS == 24 * 3600
    assert _MAX_BILI_PRIVATE_HANDLES == 64
    assert "bilibili_surf" in get_default_domain_hooks()
    hook = build_bili_domain_hook()
    assert hook.plugin_id == "bilibili_surf"
    assert {spec.frame_type for spec in hook.frame_handlers} == {
        "bili.patrol_exchange",
        "bili.memory_preferences",
        "bili.private_topic_commit",
        "bili.draft_create",
        "bili.owner_dm_video",
    }
    assert hook.state_fallback is not None


# ---------------------------------------------------------------------------
# 2. Generic DomainHook & StateFallbackProvider unit + live WS tests
# ---------------------------------------------------------------------------


def test_domain_hook_and_state_fallback_validation() -> None:
    async def _noop(*_args: Any) -> None:
        return None

    with pytest.raises(ValueError, match="collides with a core bus frame"):
        DomainFrameSpec(frame_type="world.event", handler=_noop)
    with pytest.raises(ValueError, match="non-empty"):
        DomainFrameSpec(frame_type="  ", handler=_noop)
    with pytest.raises(TypeError, match="callable"):
        DomainFrameSpec(frame_type="acme.ping", handler="not_callable")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="positive integer"):
        StateFallbackProvider(plugin_id="acme", max_kv_value_bytes=0)
    with pytest.raises(ValueError, match="positive integer"):
        StateFallbackProvider(plugin_id="acme", max_kv_value_bytes=True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="must match DomainHook.plugin_id"):
        DomainHook(
            plugin_id="acme",
            state_fallback=StateFallbackProvider(plugin_id="other"),
        )


async def test_generic_domain_hook_and_state_fallback_dispatch(settings: Any) -> None:
    store = Store(settings)
    await store.open()
    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    svc.kernel = PluginKernel()
    bus = PluginBus(settings, store, svc, use_default_hooks=False)
    await bus.initialize()

    events_seen: list[tuple[str, str, dict[str, Any]]] = []
    activities_seen: list[tuple[str, dict[str, Any], float]] = []
    state_sets_seen: list[tuple[str, Any]] = []
    state_deletes_seen: list[str] = []
    closed_sessions: list[str] = []
    echo_gate = asyncio.Event()
    echo_gate.set()

    async def _handle_acme_echo(b: Any, session: Any, frame: dict[str, Any]) -> None:
        await echo_gate.wait()
        session.domain_state.setdefault("first_echo", frame.get("msg"))
        await b.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": frame["id"],
                "ok": True,
                "result": {"echo": frame.get("msg")},
            },
        )

    async def _acme_load_fallback(_b: Any, _session: Any, state_key: str) -> StateFallbackOutcome:
        if state_key == "seed":
            return StateFallbackOutcome(True, {"from": "fallback"})
        if state_key == "broken":
            return StateFallbackOutcome(False, error="state_corrupt")
        return StateFallbackOutcome(False, None)

    async def _acme_on_state_set(_b: Any, _session: Any, state_key: str, value: Any) -> None:
        state_sets_seen.append((state_key, value))

    async def _acme_on_state_delete(_b: Any, _session: Any, state_key: str) -> bool:
        state_deletes_seen.append(state_key)
        return state_key == "legacy_only"

    async def _acme_on_world_event(
        _b: Any, session: Any, event_type: str, payload: dict[str, Any], _frame: dict[str, Any]
    ) -> None:
        events_seen.append((session.plugin_id, event_type, dict(payload)))

    async def _acme_on_activity(
        _b: Any, session: Any, frame: dict[str, Any], updated_at: float
    ) -> None:
        activities_seen.append((session.plugin_id, dict(frame), updated_at))

    def _acme_on_close(_b: Any, session: Any) -> None:
        closed_sessions.append(f"{session.plugin_id}:{session.domain_state.get('first_echo')}")

    bus.register_domain_hook(
        DomainHook(
            plugin_id="acme_plug",
            frame_handlers=(
                DomainFrameSpec(
                    frame_type="acme.echo",
                    handler=_handle_acme_echo,
                    owner_plugin_id="acme_plug",
                    reply_on_backpressure=True,
                ),
            ),
            state_fallback=StateFallbackProvider(
                plugin_id="acme_plug",
                load_fallback=_acme_load_fallback,
                on_state_set=_acme_on_state_set,
                on_state_delete=_acme_on_state_delete,
                max_kv_value_bytes=32_768,
            ),
            on_world_event=_acme_on_world_event,
            activity_handlers={"acme_pulse": _acme_on_activity},
            allowed_budget_lanes=frozenset({PATROL_LANE}),
            on_session_close=_acme_on_close,
        )
    )

    await bus.create_plugin("acme_plug", "Acme", ["actions", "sensors"])
    await bus.create_plugin("other_plug", "Other", ["actions", "sensors"])

    # 1. Foreign plugin cannot declare patrol budget lane -> 1008
    bad_lane_sock = _FakeWSSocket()
    bad_lane_task = asyncio.create_task(
        bus.serve(
            bad_lane_sock.receive,
            bad_lane_sock.send,
            bad_lane_sock.close,
            source_ip="127.0.0.1",
            plugin_id="other_plug",
        )
    )
    await bad_lane_sock.push(
        {
            "type": "plugin.hello",
            "protocol_version": 1,
            "display_name": "Other",
            "scopes": ["actions", "sensors"],
            "actions": [
                {
                    "name": "other.run",
                    "description": "Unauthorized patrol lane",
                    "budget_lane": "patrol",
                }
            ],
        }
    )
    await asyncio.wait_for(bad_lane_task, 2.0)
    assert bad_lane_sock.closed_codes == [1008]

    # 2. Foreign plugin cannot send owner-scoped hook frame or activity kind -> 1008
    for forbidden_frame in (
        {"type": "acme.echo", "id": "f-1", "msg": "hi"},
        {"type": "world.activity", "id": "f-2", "kind": "acme_pulse"},
    ):
        f_sock = _FakeWSSocket()
        f_task = asyncio.create_task(
            bus.serve(
                f_sock.receive,
                f_sock.send,
                f_sock.close,
                source_ip="127.0.0.1",
                plugin_id="other_plug",
            )
        )
        await f_sock.push(
            {
                "type": "plugin.hello",
                "protocol_version": 1,
                "display_name": "Other",
                "scopes": ["actions", "sensors"],
            }
        )
        await f_sock.recv_until(lambda m: m.get("type") == "plugin.ready")
        await f_sock.push(forbidden_frame)
        await asyncio.wait_for(f_task, 2.0)
        assert f_sock.closed_codes == [1008]

    # 3. Owner plugin exercises all generic hooks end-to-end
    sock = _FakeWSSocket()
    run = asyncio.create_task(
        bus.serve(
            sock.receive,
            sock.send,
            sock.close,
            source_ip="127.0.0.1",
            plugin_id="acme_plug",
        )
    )
    await sock.push(
        {
            "type": "plugin.hello",
            "protocol_version": 1,
            "display_name": "Acme",
            "scopes": ["actions", "sensors"],
            "actions": [
                {
                    "name": "acme.work",
                    "description": "Allowed patrol lane",
                    "budget_lane": "patrol",
                }
            ],
        }
    )
    await sock.recv_until(lambda m: m.get("type") == "plugin.ready")

    try:
        # Custom domain frame
        await sock.push({"type": "acme.echo", "id": "e-1", "msg": "hello"})
        echo_res = (await sock.recv_until(lambda m: m.get("id") == "e-1"))[-1]
        assert echo_res == {
            "type": "kernel.result",
            "id": "e-1",
            "ok": True,
            "result": {"echo": "hello"},
        }

        # State fallback: found / corrupt / missing
        await sock.push({"type": "state.get", "id": "s-seed", "key": "seed"})
        seed_res = (await sock.recv_until(lambda m: m.get("id") == "s-seed"))[-1]
        assert seed_res["result"] == {"found": True, "value": {"from": "fallback"}}

        await sock.push({"type": "state.get", "id": "s-corrupt", "key": "broken"})
        corrupt_res = (await sock.recv_until(lambda m: m.get("id") == "s-corrupt"))[-1]
        assert corrupt_res == {
            "type": "kernel.result",
            "id": "s-corrupt",
            "ok": False,
            "error": "state_corrupt",
        }

        # State set: >16 KiB allowed via max_kv_value_bytes=32_768 + triggers on_state_set
        big_val = {"blob": "x" * 20_000}
        await sock.push({"type": "state.set", "id": "s-big", "key": "big", "value": big_val})
        big_res = (await sock.recv_until(lambda m: m.get("id") == "s-big"))[-1]
        assert big_res["ok"] is True
        assert state_sets_seen == [("big", big_val)]

        # >32 KiB rejected
        await sock.push(
            {"type": "state.set", "id": "s-too-big", "key": "big2", "value": "y" * 33_000}
        )
        too_big = (await sock.recv_until(lambda m: m.get("id") == "s-too-big"))[-1]
        assert too_big["ok"] is False and too_big["error"] == "state_value_too_large"

        # State delete triggers on_state_delete
        await sock.push({"type": "state.delete", "id": "s-del", "key": "legacy_only"})
        del_res = (await sock.recv_until(lambda m: m.get("id") == "s-del"))[-1]
        assert del_res["ok"] is True and del_res["result"] == {"deleted": True}
        assert state_deletes_seen == ["legacy_only"]

        # World event & activity hooks
        await sock.push(
            {
                "type": "world.event",
                "id": "we-1",
                "event_type": "acme_tick",
                "payload": {"step": 1},
            }
        )
        await sock.recv_until(lambda m: m.get("id") == "we-1")
        assert events_seen == [("acme_plug", "acme_tick", {"step": 1})]

        await sock.push(
            {
                "type": "world.activity",
                "id": "wa-1",
                "kind": "acme_pulse",
                "updated_at": 1234.5,
            }
        )
        await sock.recv_until(lambda m: m.get("id") == "wa-1")
        assert len(activities_seen) == 1 and activities_seen[0][0] == "acme_plug"
        assert activities_seen[0][2] == 1234.5

        # Generic backpressure reply (reply_on_backpressure=True without ftype.startswith("bili."))
        echo_gate.clear()
        await sock.push({"type": "acme.echo", "id": "bp-block", "msg": "block"})
        await asyncio.sleep(0.02)
        for idx in range(65):
            await sock.push({"type": "acme.echo", "id": f"bp-{idx}", "msg": str(idx)})
        bp_res = (
            await sock.recv_until(
                lambda m: (
                    m.get("type") == "kernel.result" and m.get("error") == "plugin_backpressure"
                )
            )
        )[-1]
        assert bp_res["ok"] is False and bp_res["error"] == "plugin_backpressure"
        echo_gate.set()
    finally:
        await sock.close(1000)
        await asyncio.wait_for(run, 2.0)

    assert closed_sessions == ["acme_plug:hello"]

    # Suppressing a default hook on one bus does not mutate global defaults
    bus2 = PluginBus(settings, store, svc)
    assert bus2._get_domain_hook("bilibili_surf") is not None
    bus2.unregister_domain_hook("bilibili_surf")
    assert bus2._get_domain_hook("bilibili_surf") is None
    assert "bilibili_surf" in get_default_domain_hooks()

    await bus.close()
    await svc.stop()
    await store.close()


# ---------------------------------------------------------------------------
# 3. Canonical DDL owners & zero drifted duplicate CREATE TABLE across src/
# ---------------------------------------------------------------------------


def test_canonical_ddl_owners_and_zero_duplicate_tables() -> None:
    pattern = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_]+)", re.IGNORECASE
    )
    table_owners: dict[str, list[str]] = {}
    for py_path in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_path.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(py_path.read_text(encoding="utf-8").splitlines(), 1):
            for match in pattern.finditer(line):
                table = match.group(1).lower()
                table_owners.setdefault(table, []).append(f"{rel}:{lineno}")

    duplicates = {t: locs for t, locs in table_owners.items() if len(locs) > 1}
    assert duplicates == {}, f"Duplicate CREATE TABLE definitions found: {duplicates}"

    # Verify canonical owners for the 4 consolidated shared tables
    assert len(table_owners["admin_config"]) == 1
    assert table_owners["admin_config"][0].startswith("src/hakimi/runtime_state.py:")
    assert "CREATE TABLE IF NOT EXISTS admin_config" in ADMIN_CONFIG_DDL

    assert len(table_owners["plugin_kv_state"]) == 1
    assert table_owners["plugin_kv_state"][0].startswith("src/hakimi/plugin_bus/protocol.py:")
    assert "CREATE TABLE IF NOT EXISTS plugin_kv_state" in PLUGIN_KV_STATE_DDL

    assert len(table_owners["bili_served_private_topics"]) == 1
    assert table_owners["bili_served_private_topics"][0].startswith("src/hakimi/bili_bridge.py:")

    assert len(table_owners["bili_private_share_priority"]) == 1
    assert table_owners["bili_private_share_priority"][0].startswith("src/hakimi/bili_bridge.py:")

    # bili_watcher.SCHEMA must still compose BILI_PRIVATE_TOPICS_SCHEMA at runtime
    assert BILI_PRIVATE_TOPICS_SCHEMA.strip() in BILI_WATCHER_SCHEMA


async def test_canonical_ddl_helpers_upgrade_legacy_dbs(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    async with aiosqlite.connect(db_path, isolation_level=None) as db:
        # Simulate a legacy DB that already had bili_private_share_priority with FK clause
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "CREATE TABLE bili_watched_history ("
            "bvid TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL, "
            "created REAL NOT NULL, summary BLOB)"
        )
        await db.execute(
            "CREATE TABLE bili_private_share_priority ("
            "bvid TEXT PRIMARY KEY REFERENCES bili_watched_history(bvid) ON DELETE CASCADE, "
            "session_scope TEXT NOT NULL, expires_at REAL NOT NULL)"
        )
        await ensure_bili_private_tables(db)
        await ensure_plugin_kv_state_table(db)
        await db.commit()

        async with db.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
            names = {row[0] for row in await cur.fetchall()}
        assert {
            "bili_served_private_topics",
            "bili_private_share_priority",
            "plugin_kv_state",
        } <= names


# ---------------------------------------------------------------------------
# 4. exec_ddl_statements / split_ddl_statements + ZERO .executescript() guard
# ---------------------------------------------------------------------------


def test_split_ddl_statements_edge_cases() -> None:
    script = """
    -- Leading comment with ; and 'unmatched quote
    CREATE TABLE t1 (
      id INTEGER PRIMARY KEY,
      note TEXT NOT NULL DEFAULT 'a;b''c;d',
      "col;name" TEXT DEFAULT '',
      `tick;col` TEXT,
      [brack;col] TEXT
    );
    /* Block comment with ; and CREATE TABLE fake (x INT); */
    CREATE TABLE t2 (id INTEGER PRIMARY KEY); CREATE TABLE t3 (id INTEGER PRIMARY KEY);;;
    CREATE TRIGGER trig_t1 AFTER INSERT ON t1
    BEGIN
      INSERT INTO t2(id) VALUES (NEW.id); -- comment with END;
      INSERT INTO t3(id) SELECT CASE WHEN NEW.note = 'END;' THEN 1 ELSE NEW.id END;
    END;
    -- Trailing comment without semicolon
    """
    stmts = split_ddl_statements(script)
    assert len(stmts) == 4
    assert "CREATE TABLE t1" in stmts[0]
    assert "'a;b''c;d'" in stmts[0]
    assert "CREATE TABLE t2" in stmts[1]
    assert "CREATE TABLE t3" in stmts[2]
    assert stmts[3].startswith("CREATE TRIGGER trig_t1")
    assert stmts[3].endswith("END;")

    # Single statement without trailing semicolon is accepted
    assert split_ddl_statements("CREATE TABLE lone (id INT)") == ["CREATE TABLE lone (id INT)"]
    # Comment-only / empty scripts yield empty list
    assert split_ddl_statements("  -- only comment\n/* block */  ") == []

    # Invalid / unterminated scripts fail loudly
    with pytest.raises(ValueError, match="Unterminated"):
        split_ddl_statements("CREATE TABLE bad (x TEXT DEFAULT 'unterminated);")
    with pytest.raises(ValueError, match="Unterminated"):
        split_ddl_statements("CREATE TABLE bad (x INT); /* unclosed block")
    with pytest.raises(ValueError, match="Incomplete"):
        split_ddl_statements("CREATE TRIGGER broken AFTER INSERT ON t1 BEGIN SELECT 1;")


async def test_exec_ddl_statements_transactional_rollback_atomicity(tmp_path: Path) -> None:
    """Prove exec_ddl_statements does NOT implicitly COMMIT inside BEGIN IMMEDIATE."""
    db_path = tmp_path / "atomic.sqlite3"
    async with aiosqlite.connect(db_path, isolation_level=None) as db:
        await db.execute("BEGIN IMMEDIATE")
        bad_script = """
        CREATE TABLE atomic_probe_ok (id INTEGER PRIMARY KEY, v TEXT NOT NULL DEFAULT 'a;b');
        INSERT INTO atomic_probe_ok(id, v) VALUES (1, 'first;row');
        CREATE TABLE atomic_probe_ok2 (id INTEGER PRIMARY KEY CHECK(id > 0));
        INSERT INTO atomic_probe_ok2(id) VALUES (-1);
        """
        with pytest.raises(sqlite3.IntegrityError):
            await exec_ddl_statements(db, bad_script)
        assert db.in_transaction
        await db.rollback()

        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'atomic_probe%'"
        ) as cur:
            assert await cur.fetchall() == []

        # Succeeding script commits cleanly inside the caller's transaction
        good_script = """
        CREATE TABLE atomic_probe_ok (id INTEGER PRIMARY KEY, v TEXT NOT NULL DEFAULT 'a;b');
        CREATE TRIGGER atomic_probe_trig AFTER INSERT ON atomic_probe_ok
        BEGIN
          UPDATE atomic_probe_ok SET v = v || ';done' WHERE id = NEW.id;
        END;
        """
        await db.execute("BEGIN IMMEDIATE")
        count = await exec_ddl_statements(db, good_script)
        assert count == 2
        assert db.in_transaction
        await db.commit()

        await db.execute("INSERT INTO atomic_probe_ok(id, v) VALUES (1, 'ok')")
        async with db.execute("SELECT v FROM atomic_probe_ok WHERE id=1") as cur:
            assert (await cur.fetchone()) == ("ok;done",)


def test_zero_executescript_calls_across_src_and_submodules() -> None:
    ast_offenders: list[str] = []
    text_offenders: list[str] = []
    for py_path in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_path.relative_to(REPO_ROOT).as_posix()
        src = py_path.read_text(encoding="utf-8")
        for lineno, line in enumerate(src.splitlines(), 1):
            if ".executescript(" in line:
                text_offenders.append(f"{rel}:{lineno}: {line.strip()}")
        tree = ast.parse(src, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "executescript":
                    ast_offenders.append(f"{rel}:{node.lineno}")
                elif isinstance(func, ast.Name) and func.id == "executescript":
                    ast_offenders.append(f"{rel}:{node.lineno}")

    assert ast_offenders == [], f"Found executescript AST calls in src/: {ast_offenders}"
    assert text_offenders == [], f"Found .executescript( occurrences in src/: {text_offenders}"


@pytest.mark.sqlite_durable
async def test_store_open_preserves_wal_full_sync_and_secure_delete(settings: Any) -> None:
    st = Store(settings)
    await st.open()
    try:
        journal = await st.one("PRAGMA journal_mode")
        sync = await st.one("PRAGMA synchronous")
        sec_del = await st.one("PRAGMA secure_delete")
        assert journal is not None and str(journal[0]).lower() == "wal"
        # SQLite synchronous=FULL corresponds to 2
        assert sync is not None and int(sync[0]) == 2
        assert sec_del is not None and int(sec_del[0]) == 1
    finally:
        await st.close()
