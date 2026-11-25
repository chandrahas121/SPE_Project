import pytest

from loopserve.sql_guard import validate_sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM students",
        "SELECT COUNT(*) FROM students;",
        "select name from students where gpa > 3.5 order by gpa desc limit 5",
        "SELECT s.name FROM students s JOIN departments d ON s.dept_id = d.dept_id WHERE d.name = 'Physics'",
        "SELECT d.name, COUNT(*) AS n FROM students s JOIN departments d ON s.dept_id = d.dept_id "
        "GROUP BY d.name ORDER BY n DESC",
        "WITH top AS (SELECT name, gpa FROM students ORDER BY gpa DESC LIMIT 3) SELECT name FROM top",
        "SELECT name FROM students UNION SELECT name FROM instructors",
        "SELECT name FROM students WHERE student_id NOT IN (SELECT student_id FROM enrollments)",
        "SELECT x.title FROM (SELECT title FROM courses) AS x",
        'SELECT COUNT(*) FROM departments WHERE name = "Physics"',  # SQLite double-quoted string
        "SELECT s.* FROM students s LIMIT 1",
        "SELECT UPPER(name), ROUND(AVG(gpa), 2) FROM students GROUP BY name",
    ],
)
def test_accepts_read_only_queries(sql):
    result = validate_sql(sql)
    assert result.ok, result.reason


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE students",
        "DELETE FROM students",
        "UPDATE students SET gpa = 4.0",
        "INSERT INTO students VALUES (1, 'x', 1, 2020, 4.0)",
        "SELECT * FROM students; DROP TABLE students",
        "PRAGMA table_info(students)",
        "ATTACH DATABASE 'other.db' AS other",
        "VACUUM",
        "CREATE TABLE t (x INT)",
        "SELECT load_extension('evil')",
        "SELECT * FROM sqlite_master",
        "SELECT * FROM main.students",
        "SELECT * FROM pragma_table_info('students')",
        "SELECT name FROM pragma_table_info('students') t",
        "SELECT * FROM students, pragma_index_list('students')",
        "SELECT pragma_table_info('students')",
        "SELECT zeroblob(1000000000)",
    ],
)
def test_rejects_unsafe_queries(sql):
    result = validate_sql(sql)
    assert not result.ok
    assert result.category == "unsafe", result.reason


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "hello world",
        "SELECT * FROM professors",
        "SELECT salary_band FROM instructors",
        "SELECT q.name FROM students s",
        "SELECT FROM WHERE",
        "SELECT * FROM json_each('[1, 2]')",
    ],
)
def test_rejects_invalid_queries(sql):
    result = validate_sql(sql)
    assert not result.ok
    assert result.category == "invalid", result.reason


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT " + "SUBSTR(" * 60 + "name" + ", 1)" * 60 + " FROM students",  # real model output shape
        "SELECT " + "abs(" * 300 + "1" + ")" * 300,
        "SELECT " + "(" * 900 + "1" + ")" * 900,
        "SELECT name FROM students WHERE " + " OR ".join(["(gpa > 1"] * 150) + ")" * 150,
    ],
    ids=["model-substr-loop", "nested-calls", "nested-parens", "nested-or"],
)
def test_deeply_nested_sql_is_rejected_not_raised(sql):
    result = validate_sql(sql)
    assert not result.ok
    assert result.category == "invalid"


def test_unexpected_parser_failure_fails_closed(monkeypatch):
    import loopserve.sql_guard as guard

    def boom(*a, **k):
        raise AttributeError("sqlglot bug")

    monkeypatch.setattr(guard.sqlglot, "parse", boom)
    result = validate_sql("SELECT COUNT(*) FROM students")
    assert (result.ok, result.category) == (False, "invalid")
    assert "AttributeError" in result.reason
