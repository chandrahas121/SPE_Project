"""The fixed university database schema.

The DDL here is the single source of truth: the DB builder creates tables from
it, the SQL guard derives its table/column allowlist from it, and the prompt
shows it to the model. Its hash is the "schema version" recorded with every
model release (a schema change can change accuracy even if the model doesn't).
"""

from __future__ import annotations

import hashlib
import re

SCHEMA_DDL = """\
CREATE TABLE departments (
    dept_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    building TEXT NOT NULL,
    budget REAL NOT NULL
);
CREATE TABLE instructors (
    instructor_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    salary REAL NOT NULL,
    hire_year INTEGER NOT NULL
);
CREATE TABLE students (
    student_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    enrollment_year INTEGER NOT NULL,
    gpa REAL NOT NULL
);
CREATE TABLE courses (
    course_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL UNIQUE,
    dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    credits INTEGER NOT NULL,
    instructor_id INTEGER REFERENCES instructors(instructor_id)
);
CREATE TABLE enrollments (
    student_id INTEGER NOT NULL REFERENCES students(student_id),
    course_id INTEGER NOT NULL REFERENCES courses(course_id),
    semester TEXT NOT NULL,
    grade TEXT,
    PRIMARY KEY (student_id, course_id)
);
"""

# Value hints shown to the model so it uses the exact stored spellings.
VALUE_HINTS = """\
-- departments.name values: 'Computer Science', 'Mathematics', 'Physics', 'Chemistry', 'Biology', 'Economics', 'History', 'English'
-- enrollments.semester values: 'Fall 2024', 'Spring 2025', 'Fall 2025'
-- enrollments.grade values: 'A', 'B', 'C', 'D', 'F', or NULL while the course is in progress
"""

_TABLE_RE = re.compile(r"CREATE TABLE (\w+) \((.*?)\);", re.S)
_CONSTRAINT_PREFIXES = ("PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CHECK", "CONSTRAINT")


def parse_schema(ddl: str = SCHEMA_DDL) -> dict[str, list[str]]:
    """Return {table_name: [column, ...]} parsed from the DDL."""
    tables: dict[str, list[str]] = {}
    for name, body in _TABLE_RE.findall(ddl):
        cols = []
        for line in body.split("\n"):
            line = line.strip().rstrip(",")
            if not line or line.upper().startswith(_CONSTRAINT_PREFIXES):
                continue
            cols.append(line.split()[0])
        tables[name.lower()] = [c.lower() for c in cols]
    return tables


SCHEMA_TABLES: dict[str, list[str]] = parse_schema()
ALL_COLUMNS: frozenset[str] = frozenset(c for cols in SCHEMA_TABLES.values() for c in cols)


def schema_version() -> str:
    """Short, stable identifier of the schema (first 12 hex chars of sha256)."""
    return hashlib.sha256(SCHEMA_DDL.encode()).hexdigest()[:12]


def prompt_schema() -> str:
    """Schema text included in every prompt (training and serving must match)."""
    return SCHEMA_DDL + VALUE_HINTS
