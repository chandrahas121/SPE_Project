"""Static validation of model-generated SQL.

Generated SQL is untrusted input. This module parses it into an AST (sqlglot)
and accepts it only if it is a single read-only query that references tables
and columns from the known schema. The executor adds a second, independent
layer (read-only connection + SQLite authorizer), so a bug here alone cannot
modify the database.

Outcomes are split into two categories because they mean different things
operationally:
  * ``invalid`` - the model produced broken SQL (quality problem)
  * ``unsafe``  - the model produced something we must never run (safety problem)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from loopserve.schema import ALL_COLUMNS, SCHEMA_TABLES

# sqlglot warns when it falls back to a generic Command; we handle that ourselves.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

MAX_SQL_CHARS = 2000

ALLOWED_ROOTS: tuple[type[exp.Expression], ...] = (exp.Select, exp.SetOperation)

# Statement types that indicate an attempt to write, change schema, or touch
# the environment. Looked up defensively so a sqlglot upgrade can't crash us.
_UNSAFE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Create",
    "Alter",
    "Merge",
    "Command",
    "Pragma",
    "Attach",
    "Detach",
    "Transaction",
    "Commit",
    "Rollback",
    "Set",
    "Use",
    "Copy",
    "LoadData",
    "TruncateTable",
)
UNSAFE_NODES: tuple[type[exp.Expression], ...] = tuple(
    t for t in (getattr(exp, n, None) for n in _UNSAFE_NAMES) if t is not None
)

FORBIDDEN_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "randomblob", "zeroblob"}
)


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    sql: str
    category: str = "ok"  # ok | invalid | unsafe
    reason: str = ""


def _ok(sql: str) -> GuardResult:
    return GuardResult(True, sql)


def _invalid(sql: str, reason: str) -> GuardResult:
    return GuardResult(False, sql, "invalid", reason)


def _unsafe(sql: str, reason: str) -> GuardResult:
    return GuardResult(False, sql, "unsafe", reason)


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return node.sql_name().lower()


def _is_forbidden_function(name: str) -> bool:
    # pragma_* are SQLite's table-valued PRAGMA functions: they read schema/internal state.
    return name in FORBIDDEN_FUNCTIONS or name.startswith("pragma_")


def validate_sql(sql: str) -> GuardResult:
    """Validate a single SQL string. Never raises: anything unexpected fails closed as ``invalid``."""
    sql = (sql or "").strip()
    if not sql:
        return _invalid(sql, "empty query")
    if len(sql) > MAX_SQL_CHARS:
        return _invalid(sql, f"query longer than {MAX_SQL_CHARS} characters")
    try:
        return _analyse(sql)
    except RecursionError:
        # sqlglot's parser is recursive: ~50 nested calls (e.g. a model stuck repeating SUBSTR(SUBSTR(...)
        # exhaust Python's stack well under MAX_SQL_CHARS.
        return _invalid(sql, "query is nested too deeply")
    except Exception as e:  # noqa: BLE001 - a parser bug must reject the query, never crash the request
        return _invalid(sql, f"could not analyse query ({type(e).__name__})")


def _analyse(sql: str) -> GuardResult:
    try:
        statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
    except (ParseError, TokenError) as e:
        return _invalid(sql, f"parse error: {str(e).splitlines()[0][:200]}")

    if len(statements) == 0:
        return _invalid(sql, "no statement found")
    if len(statements) > 1:
        return _unsafe(sql, "multiple statements are not allowed")

    root = statements[0]
    for node in root.walk():
        if isinstance(node, UNSAFE_NODES):
            return _unsafe(sql, f"{type(node).__name__.upper()} statements are not allowed")
    if not isinstance(root, ALLOWED_ROOTS):
        return _invalid(sql, f"expected a SELECT query, got {type(root).__name__}")

    # Names the query itself defines (CTEs, table aliases, column aliases).
    cte_names = {c.alias_or_name.lower() for c in root.find_all(exp.CTE)}
    table_aliases = {t.alias.lower() for t in root.find_all(exp.Table) if t.alias}
    subquery_aliases = {s.alias.lower() for s in root.find_all(exp.Subquery) if s.alias}
    column_aliases = {a.alias.lower() for a in root.find_all(exp.Alias) if a.alias}
    for ta in root.find_all(exp.TableAlias):
        column_aliases.update(c.name.lower() for c in ta.columns)

    referenced_tables: set[str] = set()
    for table in root.find_all(exp.Table):
        name = table.name.lower()
        if isinstance(table.this, exp.Func):
            # Table-valued function, e.g. FROM pragma_table_info('students') or json_each(...).
            # sqlglot gives these an empty table name, so they would bypass the allowlist below.
            fname = _function_name(table.this)
            if _is_forbidden_function(fname):
                return _unsafe(sql, f"function '{fname}' is not allowed")
            return _invalid(sql, f"table-valued function '{fname}' is not supported")
        if not name:
            continue
        if table.args.get("db") or table.args.get("catalog"):
            return _unsafe(sql, "schema-qualified table names are not allowed")
        if name in cte_names:
            continue
        if name not in SCHEMA_TABLES:
            if name.startswith("sqlite_"):
                return _unsafe(sql, f"access to internal table '{name}' is not allowed")
            return _invalid(sql, f"unknown table '{name}'")
        referenced_tables.add(name)

    known_qualifiers = set(SCHEMA_TABLES) | cte_names | table_aliases | subquery_aliases
    for col in root.find_all(exp.Column):
        if isinstance(col.this, exp.Star):
            continue
        name = col.name.lower()
        qualifier = col.table.lower()
        if qualifier and qualifier not in known_qualifiers:
            return _invalid(sql, f"unknown table or alias '{qualifier}'")
        if name in ALL_COLUMNS or name in column_aliases:
            continue
        if qualifier and qualifier in (cte_names | subquery_aliases):
            continue  # column of a derived table; SQLite will check it
        # SQLite treats an unresolvable "double-quoted" identifier as a string
        # literal; models do this often (WHERE name = "Physics"). Allow it.
        if not qualifier and col.this.args.get("quoted"):
            continue
        return _invalid(sql, f"unknown column '{name}'")

    for func in root.find_all(exp.Func):
        if _is_forbidden_function(_function_name(func)):
            return _unsafe(sql, f"function '{_function_name(func)}' is not allowed")

    return _ok(sql)
