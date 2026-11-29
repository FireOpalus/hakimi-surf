"""Transactional SQLite DDL script execution without implicit COMMIT.

SQLite's `executescript` API unconditionally issues an implicit `COMMIT` before
running SQL, breaking caller transactions and leaving partial schema updates
committed on mid-script errors. This helper splits multi-statement DDL scripts
cleanly using SQLite's own `sqlite3.complete_statement()` combined with lexical
quote/comment tracking (so semicolons inside string literals, comments, and
`CREATE TRIGGER ... BEGIN ... END;` blocks are preserved) and executes each
statement via `await db.execute()` inside the caller's existing transaction/lock.
"""

from __future__ import annotations

import sqlite3
from typing import Any

__all__ = ["exec_ddl_statements", "split_ddl_statements"]


def _strip_comments_and_ws(fragment: str) -> str:
    """Return non-comment, non-whitespace SQL characters from `fragment`."""
    out: list[str] = []
    i = 0
    n = len(fragment)
    in_single = False
    in_double = False
    in_backtick = False
    in_bracket = False
    while i < n:
        ch = fragment[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and fragment[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == '"':
                if i + 1 < n and fragment[i + 1] == '"':
                    out.append('"')
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if in_backtick:
            out.append(ch)
            if ch == "`":
                if i + 1 < n and fragment[i + 1] == "`":
                    out.append("`")
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue
        if in_bracket:
            out.append(ch)
            if ch == "]":
                in_bracket = False
            i += 1
            continue
        if ch == "-" and i + 1 < n and fragment[i + 1] == "-":
            nl = fragment.find("\n", i + 2)
            if nl == -1:
                break
            i = nl + 1
            continue
        if ch == "/" and i + 1 < n and fragment[i + 1] == "*":
            end = fragment.find("*/", i + 2)
            if end == -1:
                break
            i = end + 2
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            out.append(ch)
            i += 1
            continue
        if ch == "[":
            in_bracket = True
            out.append(ch)
            i += 1
            continue
        if not ch.isspace():
            out.append(ch)
        i += 1
    return "".join(out)


def _has_sql_content(fragment: str) -> bool:
    stripped = _strip_comments_and_ws(fragment).strip(";")
    return bool(stripped)


def split_ddl_statements(sql: str) -> list[str]:
    """Split a multi-statement SQLite script into individual executable statements.

    Handles single/double/backtick/bracket quotes (with doubled-quote escapes),
    `--` line comments, `/* ... */` block comments, and `CREATE TRIGGER ... BEGIN
    ... END;` blocks using `sqlite3.complete_statement()`.
    """
    if not isinstance(sql, str):
        raise TypeError("sql must be a string")
    statements: list[str] = []
    n = len(sql)
    i = 0
    start = 0
    in_single = False
    in_double = False
    in_backtick = False
    in_bracket = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = sql[i]
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and i + 1 < n and sql[i + 1] == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_single:
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                if i + 1 < n and sql[i + 1] == "`":
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue
        if in_bracket:
            if ch == "]":
                in_bracket = False
            i += 1
            continue

        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            i += 1
            continue
        if ch == "[":
            in_bracket = True
            i += 1
            continue
        if ch == ";":
            candidate = sql[start : i + 1]
            if sqlite3.complete_statement(candidate):
                if _has_sql_content(candidate):
                    statements.append(candidate.strip())
                start = i + 1
            i += 1
            continue
        i += 1

    if in_single or in_double or in_backtick or in_bracket or in_block_comment:
        raise ValueError("Unterminated SQL literal or block comment in DDL script")

    tail = sql[start:]
    if _has_sql_content(tail):
        if sqlite3.complete_statement(tail + ";"):
            statements.append(tail.strip())
        else:
            raise ValueError("Incomplete SQL statement in DDL script")
    return statements


async def exec_ddl_statements(db: Any, sql: str) -> int:
    """Execute each statement in `sql` via `await db.execute()` without implicit COMMIT."""
    statements = split_ddl_statements(sql)
    for stmt in statements:
        await db.execute(stmt)
    return len(statements)
