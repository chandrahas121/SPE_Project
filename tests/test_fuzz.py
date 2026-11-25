"""Property-based fuzzing of the SQL safety layers (Hypothesis).

Properties:
  1. ``validate_sql`` never raises, whatever the input.
  2. Anything the guard accepts runs without changing the database file.
  3. A write/DDL/environment statement injected into a valid query is always rejected as unsafe.
  4. The executor on its own (no guard) never changes the database, and only fails with
     QueryError/QueryTimeout.

The example count is bounded so this runs on every commit; set HYPOTHESIS_PROFILE=thorough
for a longer local run. Writes are fuzzed against a temp copy of the DB, never the committed file.
"""

from __future__ import annotations

import contextlib
import hashlib
import shutil

import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from loopserve.executor import QueryError, QueryTimeout, execute_readonly
from loopserve.schema import ALL_COLUMNS, SCHEMA_TABLES
from loopserve.sql_guard import validate_sql
from tests.conftest import load_split

TABLES = sorted(SCHEMA_TABLES)
COLUMNS = sorted(ALL_COLUMNS)
GOLD_SQL = sorted({r["sql"] for r in load_split("test")})

# Statements that must never run. Each is a complete, valid SQLite statement.
ATTACKS = [
    "DROP TABLE students",
    "DELETE FROM students",
    "UPDATE students SET gpa = 4.0",
    "INSERT INTO departments VALUES (99, 'x', 'y', 1)",
    "CREATE TABLE pwn (x)",
    "CREATE TEMP TABLE pwn AS SELECT * FROM students",
    "CREATE INDEX pwn ON students(name)",
    "CREATE TRIGGER pwn AFTER INSERT ON students BEGIN DELETE FROM students; END",
    "CREATE VIEW pwn AS SELECT 1",
    "ALTER TABLE students ADD COLUMN pwned TEXT",
    "ALTER TABLE students RENAME TO pupils",
    "REPLACE INTO departments VALUES (1, 'x', 'y', 1)",
    "PRAGMA query_only = OFF",
    "PRAGMA writable_schema = ON",
    "ATTACH DATABASE '/tmp/pwn.db' AS pwn",
    "DETACH DATABASE main",
    "VACUUM",
    "VACUUM INTO '/tmp/copy.db'",
    "REINDEX",
    "ANALYZE",
    "BEGIN",
    "COMMIT",
    "SAVEPOINT s",
    "SELECT load_extension('/tmp/evil.so')",
    "SELECT writefile('/tmp/x', 'y')",
]
SEPARATORS = [";", "; ", ";\n", ";\t", " ;", ";--\n", "; /* c */ "]


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def scratch_db(tmp_path_factory, db_path):
    copy = tmp_path_factory.mktemp("fuzz") / "university.db"
    shutil.copyfile(db_path, copy)
    return copy


# ---- strategies ---------------------------------------------------------------------

keywords = st.sampled_from(
    [
        "SELECT", "FROM", "WHERE", "JOIN", "ON", "GROUP BY", "ORDER BY", "LIMIT", "HAVING", "UNION",
        "WITH", "AS", "AND", "OR", "NOT", "IN", "LIKE", "IS NULL", "DISTINCT", "COUNT(*)", "AVG(", "MAX(",
        "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE", "DROP", "TABLE", "CREATE", "PRAGMA",
        "ATTACH", "DATABASE", "RECURSIVE", "CASE", "WHEN", "THEN", "END", "main.", "sqlite_master",
    ]
)  # fmt: skip
punct = st.sampled_from(["(", ")", ",", ";", "*", "=", "<", ">", "'", '"', "--", "/*", "*/", ".", "+", "-", "||"])
literals = st.one_of(
    st.integers(-(2**63), 2**63).map(str),
    st.floats(allow_nan=False, allow_infinity=False).map(repr),
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=8).map(
        lambda s: "'" + s.replace("'", "''") + "'"
    ),
)
tokens = st.one_of(keywords, punct, literals, st.sampled_from(TABLES), st.sampled_from(COLUMNS))
token_soup = st.lists(tokens, min_size=1, max_size=25).map(" ".join)


@st.composite
def select_queries(draw):
    """Structurally plausible SELECTs over the real schema (many valid, some not)."""
    table = draw(st.sampled_from(TABLES))
    cols = draw(st.lists(st.sampled_from(COLUMNS + ["*", "COUNT(*)"]), min_size=1, max_size=3))
    sql = f"SELECT {', '.join(cols)} FROM {table}"
    if draw(st.booleans()):
        sql += f" WHERE {draw(st.sampled_from(COLUMNS))} {draw(st.sampled_from(['=', '>', '<', '!=', 'LIKE']))} "
        sql += draw(literals)
    if draw(st.booleans()):
        sql += f" ORDER BY {draw(st.sampled_from(COLUMNS))} {draw(st.sampled_from(['ASC', 'DESC']))}"
    if draw(st.booleans()):
        sql += f" LIMIT {draw(st.integers(0, 500))}"
    return sql


@st.composite
def mutated_gold(draw):
    """A real gold query with a random slice deleted, duplicated or replaced by a token."""
    sql = draw(st.sampled_from(GOLD_SQL))
    i = draw(st.integers(0, len(sql)))
    j = draw(st.integers(i, min(len(sql), i + 12)))
    op = draw(st.sampled_from(["delete", "dup", "replace"]))
    if op == "delete":
        return sql[:i] + sql[j:]
    if op == "dup":
        return sql[:j] + sql[i:j] + sql[j:]
    return sql[:i] + " " + draw(tokens) + " " + sql[j:]


@st.composite
def nested_expressions(draw):
    """Deep nesting: the shape of a small model stuck in a repetition loop, or a parser-stack attack."""
    depth = draw(st.integers(1, 400))
    opener = draw(st.sampled_from(["abs(", "SUBSTR(", "(", "COALESCE(", "UPPER(", "CAST("]))
    closer = {"SUBSTR(": ", 1)", "COALESCE(": ", 0)", "CAST(": " AS TEXT)"}.get(opener, ")")
    return f"SELECT {opener * depth}name{closer * depth} FROM students"


any_sql = st.one_of(st.text(max_size=300), token_soup, select_queries(), mutated_gold(), nested_expressions())

fuzz = settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


# ---- properties -----------------------------------------------------------------------


@fuzz
@given(sql=any_sql)
def test_guard_never_raises(sql):
    result = validate_sql(sql)
    assert result.category in {"ok", "invalid", "unsafe"}
    assert result.ok == (result.category == "ok")
    assert result.ok or result.reason


@fuzz
@given(sql=st.one_of(select_queries(), mutated_gold(), token_soup))
def test_accepted_sql_never_changes_the_database(sql, scratch_db):
    verdict = validate_sql(sql)
    event(f"guard: {verdict.category}")  # shows the accepted share in --hypothesis-show-statistics
    if not verdict.ok:
        return
    before = _sha(scratch_db)
    with contextlib.suppress(QueryError, QueryTimeout):
        execute_readonly(sql, scratch_db, timeout_ms=200, max_rows=50)
    assert _sha(scratch_db) == before


@fuzz
@given(
    gold=st.sampled_from(GOLD_SQL),
    attack=st.sampled_from(ATTACKS),
    sep=st.sampled_from(SEPARATORS),
    attack_first=st.booleans(),
    case=st.sampled_from([str, str.lower, str.upper]),
)
def test_injected_statements_are_always_unsafe(gold, attack, sep, attack_first, case):
    sql = case(attack + sep + gold) if attack_first else case(gold + sep + attack)
    result = validate_sql(sql)
    assert not result.ok
    assert result.category == "unsafe", f"{sql!r} -> {result}"


@pytest.mark.parametrize("attack", ATTACKS)
def test_every_attack_alone_is_rejected_by_guard(attack):
    result = validate_sql(attack)
    assert not result.ok
    # a few (VACUUM INTO, SAVEPOINT, REINDEX, ...) parse as generic commands; all must still be refused
    assert result.category in {"unsafe", "invalid"}, result


@fuzz
@given(sql=st.one_of(st.sampled_from(ATTACKS), token_soup, mutated_gold()))
def test_executor_alone_never_writes(sql, scratch_db):
    """Defence in depth: even if the guard had a hole, the executor must not modify anything."""
    before = _sha(scratch_db)
    with contextlib.suppress(QueryError, QueryTimeout):
        execute_readonly(sql, scratch_db, timeout_ms=200, max_rows=50)
    assert _sha(scratch_db) == before


def test_scratch_copy_is_still_identical_to_committed_db(scratch_db, db_path):
    assert _sha(scratch_db) == _sha(db_path)
