import pytest

from loopserve.prompts import build_messages, extract_sql
from loopserve.schema import SCHEMA_TABLES
from loopserve.scoring import has_top_level_order_by, normalize_sql, results_match

# ---- results_match ------------------------------------------------------------


def test_unordered_match():
    assert results_match([[1, "a"], [2, "b"]], [[2, "b"], [1, "a"]])


def test_ordered_match_respects_order():
    assert not results_match([[1], [2]], [[2], [1]], ordered=True)
    assert results_match([[2], [1]], [[2], [1]], ordered=True)


def test_column_permutation():
    assert results_match([["CS", 96]], [[96, "CS"]])


def test_float_tolerance_and_int_equivalence():
    assert results_match([[3.000001]], [[3]])
    assert results_match([[2.718281]], [[2.71828]])
    assert not results_match([[2.7]], [[2.8]])


def test_multiset_semantics():
    assert not results_match([[1], [1]], [[1]])
    assert not results_match([[1], [1], [2]], [[1], [2], [2]])


def test_empty_results():
    assert results_match([], [])
    assert not results_match([[1]], [])


def test_order_by_detection():
    assert has_top_level_order_by("SELECT name FROM students ORDER BY gpa DESC LIMIT 3")
    assert not has_top_level_order_by("SELECT name FROM (SELECT name FROM students ORDER BY gpa)")
    assert not has_top_level_order_by("SELECT COUNT(*) FROM students")


def test_normalize_sql_is_format_insensitive():
    assert normalize_sql("select  count(*)\nfrom students") == normalize_sql("SELECT COUNT(*) FROM students")


# ---- extract_sql ------------------------------------------------------------------


@pytest.mark.parametrize(
    "completion, expected",
    [
        ("SELECT COUNT(*) FROM students", "SELECT COUNT(*) FROM students"),
        ("SELECT COUNT(*) FROM students;", "SELECT COUNT(*) FROM students"),
        ("```sql\nSELECT name FROM students\n```", "SELECT name FROM students"),
        ("Here is the query:\n```\nSELECT 1\n```\nIt returns one.", "SELECT 1"),
        ("Sure! SELECT name FROM students WHERE name = 'a;b';", "SELECT name FROM students WHERE name = 'a;b'"),
        ("SELECT a FROM t\n\nThis query selects a.", "SELECT a FROM t"),
        ("WITH x AS (SELECT 1) SELECT * FROM x", "WITH x AS (SELECT 1) SELECT * FROM x"),
        ("", ""),
    ],
)
def test_extract_sql(completion, expected):
    assert extract_sql(completion) == expected


def test_prompt_contains_full_schema():
    system = build_messages("How many students?")[0]["content"]
    for table, cols in SCHEMA_TABLES.items():
        assert f"CREATE TABLE {table}" in system
        for col in cols:
            assert col in system
