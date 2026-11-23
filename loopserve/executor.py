"""Read-only, time-limited SQLite execution.

Defence in depth, independent of the AST guard:
  1. the connection is opened with ``mode=ro`` (the OS-level file handle is read-only)
  2. ``PRAGMA query_only`` is set
  3. an authorizer callback denies every action except reading the schema tables
     and calling non-dangerous functions
  4. a progress handler aborts queries that run longer than the timeout
  5. results are capped at ``max_rows``
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loopserve.schema import SCHEMA_TABLES
from loopserve.sql_guard import FORBIDDEN_FUNCTIONS

_SQLITE_SELECT = getattr(sqlite3, "SQLITE_SELECT", 21)
_SQLITE_READ = getattr(sqlite3, "SQLITE_READ", 20)
_SQLITE_FUNCTION = getattr(sqlite3, "SQLITE_FUNCTION", 31)
_SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)


class QueryTimeout(Exception):
    pass


class QueryError(Exception):
    pass


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool = False
    elapsed_ms: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def _authorizer(action: int, arg1: str | None, arg2: str | None, _db: str | None, _src: str | None) -> int:
    if action in (_SQLITE_SELECT, _SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == _SQLITE_READ:
        # arg1 = table name. Real tables arrive with db="main"; CTEs and
        # derived tables arrive with db=None and need no restriction.
        if _db is None or not arg1 or arg1.lower() in SCHEMA_TABLES:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action == _SQLITE_FUNCTION:
        if (arg2 or "").lower() in FORBIDDEN_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"database not found: {path}")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_authorizer)
    return conn


def execute_readonly(
    sql: str,
    db_path: str | Path,
    *,
    timeout_ms: int = 2000,
    max_rows: int = 200,
) -> QueryResult:
    """Execute one query. Raises QueryTimeout or QueryError on failure."""
    conn = connect_readonly(db_path)
    deadline = time.monotonic() + timeout_ms / 1000.0
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
    start = time.perf_counter()
    try:
        cur = conn.execute(sql)
        rows = cur.fetchmany(max_rows + 1)
        columns = [d[0] for d in (cur.description or [])]
    except sqlite3.OperationalError as e:
        if "interrupted" in str(e).lower():
            raise QueryTimeout(f"query exceeded {timeout_ms} ms") from e
        raise QueryError(str(e)) from e
    except sqlite3.Error as e:
        raise QueryError(str(e)) from e
    finally:
        conn.close()
    truncated = len(rows) > max_rows
    return QueryResult(
        columns=columns,
        rows=[list(r) for r in rows[:max_rows]],
        truncated=truncated,
        elapsed_ms=(time.perf_counter() - start) * 1000,
    )
