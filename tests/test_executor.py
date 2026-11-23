import sqlite3

import pytest

from loopserve.executor import QueryError, QueryTimeout, execute_readonly


def test_executes_select(db_path):
    res = execute_readonly("SELECT COUNT(*) FROM departments", db_path)
    assert res.columns == ["COUNT(*)"]
    assert res.rows == [[8]]
    assert not res.truncated


def test_row_cap(db_path):
    res = execute_readonly("SELECT name FROM students", db_path, max_rows=10)
    assert len(res.rows) == 10
    assert res.truncated


def test_timeout_aborts_runaway_query(db_path):
    runaway = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c"
    with pytest.raises(QueryTimeout):
        execute_readonly(runaway, db_path, timeout_ms=200)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM students",
        "UPDATE students SET gpa = 0",
        "DROP TABLE students",
        "PRAGMA query_only = OFF",
        "SELECT * FROM sqlite_master",
    ],
)
def test_executor_blocks_writes_even_without_guard(db_path, sql):
    """Defence in depth: the executor alone must refuse anything but reads."""
    with pytest.raises(QueryError):
        execute_readonly(sql, db_path)
    # and the data is untouched
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM students").fetchone()[0] == 420
    conn.close()


def test_missing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        execute_readonly("SELECT 1", tmp_path / "nope.db")
