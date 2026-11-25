"""Reproducibility: regenerating the database and dataset from the seed reproduces the committed data exactly.

The committed manifest pins the hashes. If a library upgrade (sqlglot, Python's
``random``), a schema edit or a template edit changes the output, this test fails
and tells you to regenerate and commit the data together with the manifest.
"""

from __future__ import annotations

import random
import sqlite3

import pytest

from scripts import build_db, make_dataset
from tests.conftest import DATA_DIR


@pytest.fixture(scope="module")
def regenerated(tmp_path_factory):
    out = tmp_path_factory.mktemp("data")
    db = out / "university.db"
    digest = build_db.build(db)
    manifest = make_dataset.main(out, db)
    return {"dir": out, "db": db, "digest": digest, "manifest": manifest}


def test_database_regenerates_to_committed_content(regenerated, db_path):
    assert regenerated["digest"] == build_db.db_content_hash(db_path)
    assert regenerated["digest"] == build_db.db_content_hash(regenerated["db"])


def test_dataset_regenerates_byte_for_byte(regenerated):
    out = regenerated["dir"]
    assert (out / "manifest.json").read_bytes() == (DATA_DIR / "manifest.json").read_bytes()
    for name in ("train", "dev", "test", "golden"):
        rel = f"splits/{name}.jsonl"
        assert (out / rel).read_bytes() == (DATA_DIR / rel).read_bytes(), f"{rel} differs after regeneration"


def test_build_is_idempotent_and_overwrites(tmp_path):
    db = tmp_path / "sub" / "u.db"
    first = build_db.build(db)
    assert build_db.build(db) == first  # existing file is replaced, not appended to


def test_different_seed_changes_content(tmp_path):
    assert build_db.build(tmp_path / "a.db", seed=1) != build_db.build(tmp_path / "b.db", seed=2)


def test_db_invariants(db_path):
    conn = sqlite3.connect(db_path)
    try:
        q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
        assert q("SELECT COUNT(*) FROM students") == build_db.N_STUDENTS
        assert q("SELECT COUNT(*) FROM departments") == len(build_db.DEPARTMENTS)
        # distinct GPAs and salaries: ORDER BY ... LIMIT questions have no ties
        assert q("SELECT COUNT(DISTINCT gpa) FROM students") == build_db.N_STUDENTS
        assert q("SELECT COUNT(DISTINCT salary) = COUNT(*) FROM instructors") == 1
        # in-progress semester has no grades; completed ones always do
        assert q("SELECT COUNT(*) FROM enrollments WHERE semester = 'Fall 2025' AND grade IS NOT NULL") == 0
        assert q("SELECT COUNT(*) FROM enrollments WHERE semester != 'Fall 2025' AND grade IS NULL") == 0
        unassigned = {r[0] for r in conn.execute("SELECT title FROM courses WHERE instructor_id IS NULL")}
        assert unassigned == build_db.UNASSIGNED_COURSES
    finally:
        conn.close()


# ---- make_dataset helpers -----------------------------------------------------


def test_unknown_param_kind_is_rejected(db_path):
    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(ValueError, match="unknown param kind"):
            make_dataset.param_sets("planet", conn, random.Random(0))
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("rows", "usable"),
    [
        ([], False),
        ([(0,)], False),
        ([(None,)], False),
        ([(5,)], True),
        ([("a", 0)], True),
        ([(i,) for i in range(make_dataset.MAX_GOLD_ROWS)], True),
        ([(i,) for i in range(make_dataset.MAX_GOLD_ROWS + 1)], False),
    ],
)
def test_usable_filters_weak_or_huge_answers(rows, usable):
    assert make_dataset._usable(rows) is usable


def test_template_ids_are_unique_and_every_category_reaches_golden(splits):
    ids = [t.id for t in make_dataset.TEMPLATES]
    assert len(ids) == len(set(ids))
    assert {r["category"] for r in splits["golden"]} == {r["category"] for r in splits["test"]}
    assert len(splits["golden"]) == make_dataset.GOLDEN_SIZE


def test_tie_at_limit_boundary_aborts_generation(db_path, monkeypatch):
    tie = make_dataset.T(
        "tie",
        "order_limit",
        ("q",),
        "SELECT name FROM departments ORDER BY building LIMIT 1",
        tie_sql="SELECT building FROM departments WHERE building = 'Curie Center'",
    )
    monkeypatch.setattr(make_dataset, "TEMPLATES", [tie])
    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(SystemExit, match="tie at LIMIT boundary"):
            make_dataset.build_instances(conn)
    finally:
        conn.close()


def test_duplicate_sql_across_templates_merges_questions(db_path, monkeypatch):
    a = make_dataset.T("a", "count", ("How many students?",), "SELECT COUNT(*) FROM students")
    b = make_dataset.T("b", "count", ("Number of students?",), "select count(*) from students")
    monkeypatch.setattr(make_dataset, "TEMPLATES", [a, b])
    conn = sqlite3.connect(db_path)
    try:
        instances = make_dataset.build_instances(conn)
    finally:
        conn.close()
    assert len(instances) == 1
    assert instances[0]["questions"] == ["How many students?", "Number of students?"]
