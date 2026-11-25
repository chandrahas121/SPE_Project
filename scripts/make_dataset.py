"""Generate the versioned question/SQL dataset from templates.

    python -m scripts.make_dataset

Outputs data/splits/{train,dev,test,golden}.jsonl and data/manifest.json.

Split policy (prevents leakage between training and evaluation):
  * An "instance" is one (template, parameters) pair = one gold SQL query.
    All paraphrases of an instance go to the same split, so the test set never
    contains a reworded training question.
  * HOLDOUT templates appear only in test (``unseen_template = true``) to
    measure generalisation to query shapes never seen in training.
  * train keeps every paraphrase; dev/test keep one paraphrase per instance.
  * golden = a fixed, category-stratified subset of test used by the canary
    rollout analysis Job (fast enough to run during a rollout).
Every gold query is executed; instances with empty/zero results, too many
rows, or ties at an ORDER BY ... LIMIT boundary are dropped or rejected.
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from loopserve.schema import schema_version
from loopserve.scoring import normalize_sql
from scripts.build_db import DB_PATH, db_content_hash

SEED = 816
DATA_DIR = DB_PATH.parent
SPLIT_DIR = DATA_DIR / "splits"
MANIFEST = DATA_DIR / "manifest.json"
MAX_GOLD_ROWS = 200
GOLDEN_SIZE = 30
DATASET_VERSION = "v1"


@dataclass(frozen=True)
class T:
    id: str
    category: str
    questions: tuple[str, ...]
    sql: str
    params: str = "none"
    holdout: bool = False
    tie_sql: str | None = None  # returns the ORDER BY key for top n+1 rows


TEMPLATES: list[T] = [
    # ---- single table -------------------------------------------------------
    T(
        "count_students",
        "count",
        ("How many students are there?", "What is the total number of students?", "Count all students."),
        "SELECT COUNT(*) FROM students",
    ),
    T(
        "count_instructors",
        "count",
        ("How many instructors are there?", "What is the total number of instructors at the university?"),
        "SELECT COUNT(*) FROM instructors",
    ),
    T(
        "students_enrolled_year",
        "count",
        (
            "How many students enrolled in {year}?",
            "What is the number of students whose enrollment year is {year}?",
            "Count the students who started in {year}.",
        ),
        "SELECT COUNT(*) FROM students WHERE enrollment_year = {year}",
        "year",
    ),
    T(
        "dept_building",
        "lookup",
        ("Which building is the {dept} department in?", "Where is the {dept} department located?"),
        "SELECT building FROM departments WHERE name = '{dept}'",
        "dept",
    ),
    T(
        "dept_budget",
        "lookup",
        ("What is the budget of the {dept} department?", "How much budget does {dept} have?"),
        "SELECT budget FROM departments WHERE name = '{dept}'",
        "dept",
    ),
    T(
        "depts_in_building",
        "filter",
        ("List the departments located in {building}.", "Which departments are housed in {building}?"),
        "SELECT name FROM departments WHERE building = '{building}'",
        "building",
    ),
    T(
        "depts_budget_over",
        "filter",
        ("Which departments have a budget greater than {budget}?", "List departments with a budget above {budget}."),
        "SELECT name FROM departments WHERE budget > {budget}",
        "budget",
    ),
    T(
        "avg_gpa_all",
        "aggregate",
        ("What is the average GPA of all students?", "What is the mean student GPA?"),
        "SELECT AVG(gpa) FROM students",
    ),
    T(
        "students_gpa_above",
        "count",
        ("How many students have a GPA above {gpa}?", "Count students with a GPA greater than {gpa}."),
        "SELECT COUNT(*) FROM students WHERE gpa > {gpa}",
        "gpa",
    ),
    T(
        "top_n_students_gpa",
        "order_limit",
        ("List the names of the top {n} students by GPA.", "Who are the {n} students with the highest GPA?"),
        "SELECT name FROM students ORDER BY gpa DESC LIMIT {n}",
        "n",
    ),
    T(
        "highest_paid_instructor",
        "order_limit",
        ("Who is the highest paid instructor?", "Which instructor earns the most?"),
        "SELECT name FROM instructors ORDER BY salary DESC LIMIT 1",
    ),
    T(
        "instructors_hired_after",
        "filter",
        ("Which instructors were hired after {hire_year}?", "List the instructors hired later than {hire_year}."),
        "SELECT name FROM instructors WHERE hire_year > {hire_year}",
        "hire_year",
    ),
    T(
        "instructors_salary_over",
        "count",
        ("How many instructors earn more than {salary}?", "Count the instructors with a salary above {salary}."),
        "SELECT COUNT(*) FROM instructors WHERE salary > {salary}",
        "salary",
    ),
    T(
        "course_credits",
        "lookup",
        ("How many credits is {course} worth?", "What is the credit value of the course {course}?"),
        "SELECT credits FROM courses WHERE title = '{course}'",
        "course",
    ),
    T(
        "courses_with_credits",
        "count",
        ("How many courses are worth {credits} credits?", "Count the {credits}-credit courses."),
        "SELECT COUNT(*) FROM courses WHERE credits = {credits}",
        "credits",
    ),
    T(
        "total_budget",
        "aggregate",
        ("What is the total budget of all departments?", "What is the combined budget across departments?"),
        "SELECT SUM(budget) FROM departments",
    ),
    T(
        "ungraded_enrollments",
        "null",
        (
            "How many enrollments do not have a grade yet?",
            "How many course enrollments are still in progress without a grade?",
        ),
        "SELECT COUNT(*) FROM enrollments WHERE grade IS NULL",
    ),
    T(
        "courses_without_instructor",
        "null",
        ("Which courses have no instructor assigned?", "List the courses that do not have an instructor."),
        "SELECT title FROM courses WHERE instructor_id IS NULL",
    ),
    # ---- joins --------------------------------------------------------------
    T(
        "count_students_in_dept",
        "join",
        (
            "How many students are enrolled in the {dept} department?",
            "Count the students in {dept}.",
            "What is the number of students majoring in {dept}?",
        ),
        "SELECT COUNT(*) FROM students s JOIN departments d ON s.dept_id = d.dept_id WHERE d.name = '{dept}'",
        "dept",
    ),
    T(
        "instructors_in_dept",
        "join",
        ("List the instructors in the {dept} department.", "Name all instructors who belong to the {dept} department."),
        "SELECT i.name FROM instructors i JOIN departments d ON i.dept_id = d.dept_id WHERE d.name = '{dept}'",
        "dept",
    ),
    T(
        "instructor_count_dept",
        "join",
        ("How many instructors does the {dept} department have?", "Count the instructors in {dept}."),
        "SELECT COUNT(*) FROM instructors i JOIN departments d ON i.dept_id = d.dept_id WHERE d.name = '{dept}'",
        "dept",
    ),
    T(
        "avg_salary_dept",
        "join",
        ("What is the average salary of instructors in {dept}?", "What do {dept} instructors earn on average?"),
        "SELECT AVG(i.salary) FROM instructors i JOIN departments d ON i.dept_id = d.dept_id WHERE d.name = '{dept}'",
        "dept",
    ),
    T(
        "courses_in_dept",
        "join",
        ("What courses does the {dept} department offer?", "List all course titles in {dept}."),
        "SELECT c.title FROM courses c JOIN departments d ON c.dept_id = d.dept_id WHERE d.name = '{dept}'",
        "dept",
    ),
    T(
        "avg_gpa_dept",
        "join",
        ("What is the average GPA of students in {dept}?", "What is the mean GPA of {dept} students?"),
        "SELECT AVG(s.gpa) FROM students s JOIN departments d ON s.dept_id = d.dept_id WHERE d.name = '{dept}'",
        "dept",
    ),
    T(
        "dept_of_course",
        "join",
        ("Which department offers {course}?", "What department does the course {course} belong to?"),
        "SELECT d.name FROM courses c JOIN departments d ON c.dept_id = d.dept_id WHERE c.title = '{course}'",
        "course",
    ),
    T(
        "course_instructor",
        "join",
        ("Who teaches {course}?", "Which instructor teaches the course {course}?"),
        "SELECT i.name FROM courses c JOIN instructors i ON c.instructor_id = i.instructor_id WHERE c.title = '{course}'",
        "course_with_instructor",
    ),
    T(
        "courses_by_instructor",
        "join",
        ("Which courses are taught by {instructor}?", "List the courses that {instructor} teaches."),
        "SELECT c.title FROM courses c JOIN instructors i ON c.instructor_id = i.instructor_id "
        "WHERE i.name = '{instructor}'",
        "instructor_teaching",
    ),
    T(
        "student_dept",
        "join",
        ("Which department is {student} in?", "What is {student}'s department?"),
        "SELECT d.name FROM students s JOIN departments d ON s.dept_id = d.dept_id WHERE s.name = '{student}'",
        "student",
    ),
    T(
        "student_gpa",
        "lookup",
        ("What is the GPA of {student}?", "What GPA does {student} have?"),
        "SELECT gpa FROM students WHERE name = '{student}'",
        "student",
    ),
    T(
        "students_dept_year",
        "join",
        (
            "How many {dept} students enrolled in {year}?",
            "Count the students in {dept} whose enrollment year is {year}.",
        ),
        "SELECT COUNT(*) FROM students s JOIN departments d ON s.dept_id = d.dept_id "
        "WHERE d.name = '{dept}' AND s.enrollment_year = {year}",
        "dept_year",
    ),
    T(
        "course_enrollment_count",
        "join",
        ("How many students are enrolled in {course}?", "How many students took {course}?"),
        "SELECT COUNT(*) FROM enrollments e JOIN courses c ON e.course_id = c.course_id WHERE c.title = '{course}'",
        "course",
    ),
    T(
        "course_semester_count",
        "join",
        ("How many students enrolled in {course} in {semester}?", "Count enrollments in {course} for {semester}."),
        "SELECT COUNT(*) FROM enrollments e JOIN courses c ON e.course_id = c.course_id "
        "WHERE c.title = '{course}' AND e.semester = '{semester}'",
        "course_semester",
    ),
    T(
        "students_in_course_semester",
        "multi_join",
        (
            "List the names of students enrolled in {course} during {semester}.",
            "Which students took {course} in {semester}?",
        ),
        "SELECT s.name FROM students s JOIN enrollments e ON s.student_id = e.student_id "
        "JOIN courses c ON e.course_id = c.course_id WHERE c.title = '{course}' AND e.semester = '{semester}'",
        "course_semester",
    ),
    T(
        "courses_of_student",
        "multi_join",
        ("Which courses has {student} taken?", "List the courses {student} is enrolled in."),
        "SELECT c.title FROM courses c JOIN enrollments e ON c.course_id = e.course_id "
        "JOIN students s ON e.student_id = s.student_id WHERE s.name = '{student}'",
        "student",
    ),
    T(
        "grade_count_course",
        "join",
        ("How many students received a grade of {grade} in {course}?", "Count the {grade} grades given in {course}."),
        "SELECT COUNT(*) FROM enrollments e JOIN courses c ON e.course_id = c.course_id "
        "WHERE c.title = '{course}' AND e.grade = '{grade}'",
        "course_grade",
    ),
    T(
        "failed_course",
        "join",
        ("How many students failed {course}?", "How many F grades were given in {course}?"),
        "SELECT COUNT(*) FROM enrollments e JOIN courses c ON e.course_id = c.course_id "
        "WHERE c.title = '{course}' AND e.grade = 'F'",
        "course_with_f",
    ),
    # ---- group by / having ----------------------------------------------------
    T(
        "students_per_dept",
        "group_by",
        ("How many students are in each department?", "Show the number of students per department."),
        "SELECT d.name, COUNT(*) FROM students s JOIN departments d ON s.dept_id = d.dept_id GROUP BY d.name",
    ),
    T(
        "avg_gpa_per_dept",
        "group_by",
        ("What is the average GPA in each department?", "Show the mean GPA for every department."),
        "SELECT d.name, AVG(s.gpa) FROM students s JOIN departments d ON s.dept_id = d.dept_id GROUP BY d.name",
    ),
    T(
        "courses_per_dept",
        "group_by",
        ("How many courses does each department offer?", "Show the number of courses per department."),
        "SELECT d.name, COUNT(*) FROM courses c JOIN departments d ON c.dept_id = d.dept_id GROUP BY d.name",
    ),
    T(
        "enrollments_per_semester",
        "group_by",
        ("How many enrollments are there in each semester?", "Show the enrollment count per semester."),
        "SELECT semester, COUNT(*) FROM enrollments GROUP BY semester",
    ),
    T(
        "grade_distribution_course",
        "group_by",
        (
            "Show the distribution of assigned grades in {course}.",
            "How many of each assigned grade were given in {course}?",
        ),
        "SELECT e.grade, COUNT(*) FROM enrollments e JOIN courses c ON e.course_id = c.course_id "
        "WHERE c.title = '{course}' AND e.grade IS NOT NULL GROUP BY e.grade",
        "course",
    ),
    T(
        "dept_most_students",
        "order_limit",
        ("Which department has the most students?", "What is the largest department by number of students?"),
        "SELECT d.name FROM students s JOIN departments d ON s.dept_id = d.dept_id GROUP BY d.name "
        "ORDER BY COUNT(*) DESC LIMIT 1",
        tie_sql="SELECT COUNT(*) FROM students GROUP BY dept_id ORDER BY COUNT(*) DESC LIMIT 2",
    ),
    T(
        "instructors_multiple_courses",
        "having",
        ("Which instructors teach more than one course?", "List instructors who teach at least two courses."),
        "SELECT i.name FROM instructors i JOIN courses c ON i.instructor_id = c.instructor_id "
        "GROUP BY i.instructor_id HAVING COUNT(*) > 1",
    ),
    T(
        "depts_more_than_k_students",
        "having",
        ("Which departments have more than {k} students?", "List the departments with over {k} students."),
        "SELECT d.name FROM students s JOIN departments d ON s.dept_id = d.dept_id GROUP BY d.name "
        "HAVING COUNT(*) > {k}",
        "k_students",
    ),
    T(
        "top_n_students_dept",
        "order_limit",
        (
            "Who are the top {n} students by GPA in {dept}?",
            "List the {n} highest-GPA students in the {dept} department.",
        ),
        "SELECT s.name FROM students s JOIN departments d ON s.dept_id = d.dept_id WHERE d.name = '{dept}' "
        "ORDER BY s.gpa DESC LIMIT {n}",
        "dept_n",
    ),
    # ---- nested ---------------------------------------------------------------
    T(
        "students_no_enrollment",
        "nested",
        ("How many students are not enrolled in any course?", "Count the students who have no enrollments."),
        "SELECT COUNT(*) FROM students WHERE student_id NOT IN (SELECT student_id FROM enrollments)",
    ),
    T(
        "instructors_no_courses",
        "nested",
        ("Which instructors do not teach any course?", "List instructors who have no courses assigned."),
        "SELECT name FROM instructors WHERE instructor_id NOT IN "
        "(SELECT instructor_id FROM courses WHERE instructor_id IS NOT NULL)",
    ),
    # ---- held-out templates: test split only ----------------------------------
    T(
        "students_above_avg_in_dept",
        "nested",
        (
            "How many students in {dept} have a GPA higher than the overall average GPA?",
            "Count {dept} students whose GPA is above the university average.",
        ),
        "SELECT COUNT(*) FROM students s JOIN departments d ON s.dept_id = d.dept_id WHERE d.name = '{dept}' "
        "AND s.gpa > (SELECT AVG(gpa) FROM students)",
        "dept",
        holdout=True,
    ),
    T(
        "dept_highest_avg_salary",
        "order_limit",
        (
            "Which department has the highest average instructor salary?",
            "In which department do instructors earn the most on average?",
        ),
        "SELECT d.name FROM instructors i JOIN departments d ON i.dept_id = d.dept_id GROUP BY d.name "
        "ORDER BY AVG(i.salary) DESC LIMIT 1",
        holdout=True,
        tie_sql="SELECT AVG(salary) FROM instructors GROUP BY dept_id ORDER BY AVG(salary) DESC LIMIT 2",
    ),
    T(
        "course_most_enrollments",
        "order_limit",
        ("Which course has the most enrollments?", "What is the most popular course by enrollment count?"),
        "SELECT c.title FROM courses c JOIN enrollments e ON c.course_id = e.course_id GROUP BY c.course_id "
        "ORDER BY COUNT(*) DESC LIMIT 1",
        holdout=True,
        tie_sql="SELECT COUNT(*) FROM enrollments GROUP BY course_id ORDER BY COUNT(*) DESC LIMIT 2",
    ),
    T(
        "students_gpa_between",
        "filter",
        ("How many students have a GPA between {lo} and {hi}?", "Count students whose GPA is from {lo} to {hi}."),
        "SELECT COUNT(*) FROM students WHERE gpa BETWEEN {lo} AND {hi}",
        "gpa_range",
        holdout=True,
    ),
    T(
        "max_salary_dept",
        "join",
        ("What is the highest instructor salary in {dept}?", "What is the top salary among {dept} instructors?"),
        "SELECT MAX(i.salary) FROM instructors i JOIN departments d ON i.dept_id = d.dept_id WHERE d.name = '{dept}'",
        "dept",
        holdout=True,
    ),
]


def _col(conn: sqlite3.Connection, sql: str) -> list:
    return [r[0] for r in conn.execute(sql)]


def param_sets(kind: str, conn: sqlite3.Connection, rng: random.Random) -> list[dict]:
    depts = _col(conn, "SELECT name FROM departments ORDER BY dept_id")
    if kind == "none":
        return [{}]
    if kind == "dept":
        return [{"dept": d} for d in depts]
    if kind == "year":
        return [{"year": y} for y in range(2019, 2026)]
    if kind == "hire_year":
        return [{"hire_year": y} for y in (2005, 2010, 2015, 2020)]
    if kind == "building":
        return [{"building": b} for b in _col(conn, "SELECT DISTINCT building FROM departments ORDER BY building")]
    if kind == "budget":
        return [{"budget": b} for b in (1000000, 2500000, 3000000)]
    if kind == "gpa":
        return [{"gpa": g} for g in (3.0, 3.5, 3.8)]
    if kind == "gpa_range":
        return [{"lo": lo, "hi": hi} for lo, hi in ((2.5, 3.0), (3.0, 3.5), (3.25, 3.75))]
    if kind == "n":
        return [{"n": n} for n in (3, 5, 10)]
    if kind == "salary":
        return [{"salary": s} for s in (90000, 120000, 150000)]
    if kind == "credits":
        return [{"credits": c} for c in (2, 3, 4)]
    if kind == "k_students":
        return [{"k": k} for k in (40, 55, 70)]
    if kind == "course":
        return [{"course": c} for c in rng.sample(_col(conn, "SELECT title FROM courses ORDER BY course_id"), 10)]
    if kind == "course_with_instructor":
        titles = _col(conn, "SELECT title FROM courses WHERE instructor_id IS NOT NULL ORDER BY course_id")
        return [{"course": c} for c in rng.sample(titles, 8)]
    if kind == "instructor_teaching":
        names = _col(
            conn,
            "SELECT DISTINCT i.name FROM instructors i JOIN courses c "
            "ON i.instructor_id = c.instructor_id ORDER BY i.instructor_id",
        )
        return [{"instructor": n} for n in rng.sample(names, 8)]
    if kind == "student":
        names = _col(
            conn,
            "SELECT name FROM students WHERE student_id IN (SELECT student_id FROM enrollments) ORDER BY student_id",
        )
        return [{"student": n} for n in rng.sample(names, 8)]
    if kind == "dept_year":
        return [{"dept": rng.choice(depts), "year": rng.randint(2019, 2025)} for _ in range(8)]
    if kind == "dept_n":
        return [{"dept": d, "n": rng.choice((3, 5))} for d in depts]
    if kind == "course_semester":
        pairs = conn.execute(
            "SELECT DISTINCT c.title, e.semester FROM enrollments e JOIN courses c "
            "ON e.course_id = c.course_id ORDER BY c.course_id, e.semester"
        ).fetchall()
        return [{"course": c, "semester": s} for c, s in rng.sample(pairs, 8)]
    if kind == "course_grade":
        pairs = conn.execute(
            "SELECT DISTINCT c.title, e.grade FROM enrollments e JOIN courses c "
            "ON e.course_id = c.course_id WHERE e.grade IS NOT NULL "
            "ORDER BY c.course_id, e.grade"
        ).fetchall()
        return [{"course": c, "grade": g} for c, g in rng.sample(pairs, 8)]
    if kind == "course_with_f":
        titles = _col(
            conn,
            "SELECT DISTINCT c.title FROM enrollments e JOIN courses c ON e.course_id = c.course_id "
            "WHERE e.grade = 'F' ORDER BY c.course_id",
        )
        return [{"course": c} for c in rng.sample(titles, 6)]
    raise ValueError(f"unknown param kind {kind}")


def _usable(rows: list[tuple]) -> bool:
    if not rows or len(rows) > MAX_GOLD_ROWS:
        return False
    if len(rows) == 1 and len(rows[0]) == 1 and rows[0][0] in (0, None):
        return False  # a zero count / NULL aggregate is a weak test of understanding
    return True


def build_instances(conn: sqlite3.Connection) -> list[dict]:
    instances, seen_sql = [], {}
    for t in TEMPLATES:
        rng = random.Random(f"{SEED}-{t.id}")
        for params in param_sets(t.params, conn, rng):
            sql = t.sql.format(**params)
            rows = conn.execute(sql).fetchall()
            if not _usable(rows):
                continue
            if t.tie_sql:
                keys = [r[0] for r in conn.execute(t.tie_sql.format(**params))]
                if len(keys) > 1 and keys[0] == keys[1]:
                    raise SystemExit(f"tie at LIMIT boundary in template {t.id}; change the DB seed")
            key = normalize_sql(sql)
            if key in seen_sql:
                seen_sql[key]["questions"].extend(q.format(**params) for q in t.questions)
                continue
            inst = {
                "template": t.id,
                "category": t.category,
                "holdout": t.holdout,
                "sql": sql,
                "questions": [q.format(**params) for q in t.questions],
            }
            seen_sql[key] = inst
            instances.append(inst)
    return instances


def split_instances(instances: list[dict]) -> dict[str, list[dict]]:
    rng = random.Random(SEED)
    held = [i for i in instances if i["holdout"]]
    pool = [i for i in instances if not i["holdout"]]
    rng.shuffle(pool)
    n_train, n_dev = int(len(pool) * 0.70), int(len(pool) * 0.10)
    parts = {"train": pool[:n_train], "dev": pool[n_train : n_train + n_dev], "test": pool[n_train + n_dev :] + held}

    splits: dict[str, list[dict]] = {}
    for name, insts in parts.items():
        rows = []
        for inst in insts:
            questions = inst["questions"] if name == "train" else [rng.choice(inst["questions"])]
            for q in questions:
                rows.append(
                    {
                        "question": q,
                        "sql": inst["sql"],
                        "template": inst["template"],
                        "category": inst["category"],
                        "unseen_template": inst["holdout"],
                    }
                )
        rows.sort(key=lambda r: (r["template"], r["sql"], r["question"]))
        for idx, r in enumerate(rows):
            r["id"] = f"{name}-{idx:04d}"
        splits[name] = rows

    # Golden set: round-robin over categories for coverage, deterministic.
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for r in splits["test"]:
        by_cat[r["category"]].append(r)
    for rows in by_cat.values():
        rng.shuffle(rows)
    golden, cats = [], sorted(by_cat)
    while len(golden) < GOLDEN_SIZE and any(by_cat.values()):
        for c in cats:
            if by_cat[c] and len(golden) < GOLDEN_SIZE:
                golden.append(by_cat[c].pop())
    splits["golden"] = sorted(golden, key=lambda r: r["id"])
    return splits


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(splits: dict[str, list[dict]], data_dir: Path = DATA_DIR, db_path: Path = DB_PATH) -> dict:
    split_dir = data_dir / "splits"
    split_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "dataset_version": DATASET_VERSION,
        "seed": SEED,
        "schema_version": schema_version(),
        "db_content_sha256": db_content_hash(db_path),
        "splits": {},
    }
    for name, rows in splits.items():
        path = split_dir / f"{name}.jsonl"
        with path.open("w", encoding="utf-8", newline="\n") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n")
        manifest["splits"][name] = {"file": f"splits/{name}.jsonl", "count": len(rows), "sha256": sha256_file(path)}
    (data_dir / MANIFEST.name).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


def main(data_dir: Path = DATA_DIR, db_path: Path = DB_PATH) -> dict:
    """Generate splits + manifest into ``data_dir`` from the database at ``db_path``."""
    conn = sqlite3.connect(db_path)
    instances = build_instances(conn)
    conn.close()
    manifest = write(split_instances(instances), data_dir, db_path)
    print(f"{len(instances)} instances from {len(TEMPLATES)} templates")
    for name, info in manifest["splits"].items():
        print(f"  {name:6s} {info['count']:4d} examples  sha256={info['sha256'][:12]}")
    return manifest


if __name__ == "__main__":
    main()
