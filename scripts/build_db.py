"""Build data/university.db deterministically from a fixed seed.

    python -m scripts.build_db

The same seed always produces the same rows, and the content hash is recorded
in data/manifest.json so any drift is caught by the test suite.
"""

from __future__ import annotations

import hashlib
import random
import sqlite3
import sys
from pathlib import Path

from loopserve.schema import SCHEMA_DDL

SEED = 816
DB_PATH = Path(__file__).resolve().parent.parent / "data" / "university.db"

DEPARTMENTS = [  # name, building, budget, n_instructors, student_weight
    ("Computer Science", "Turing Hall", 4_800_000, 7, 0.21),
    ("Mathematics", "Gauss Building", 2_100_000, 6, 0.12),
    ("Physics", "Curie Center", 3_500_000, 5, 0.10),
    ("Chemistry", "Curie Center", 2_900_000, 5, 0.09),
    ("Biology", "Darwin Hall", 3_100_000, 6, 0.15),
    ("Economics", "Smith Hall", 1_800_000, 5, 0.13),
    ("History", "Heritage Hall", 950_000, 4, 0.08),
    ("English", "Heritage Hall", 1_150_000, 4, 0.12),
]

COURSES = {
    "Computer Science": [
        "Introduction to Programming",
        "Data Structures",
        "Algorithms",
        "Operating Systems",
        "Databases",
        "Machine Learning",
        "Computer Networks",
        "Compilers",
    ],
    "Mathematics": [
        "Calculus I",
        "Calculus II",
        "Linear Algebra",
        "Probability",
        "Real Analysis",
        "Discrete Mathematics",
    ],
    "Physics": ["Mechanics", "Electromagnetism", "Quantum Physics", "Thermodynamics", "Astrophysics"],
    "Chemistry": [
        "General Chemistry",
        "Organic Chemistry",
        "Physical Chemistry",
        "Analytical Chemistry",
        "Polymer Science",
    ],
    "Biology": [
        "Cell Biology",
        "Genetics",
        "Ecology",
        "Microbiology",
        "Evolution",
        "Neuroscience",
        "Molecular Biology",
    ],
    "Economics": [
        "Microeconomics",
        "Macroeconomics",
        "Econometrics",
        "Game Theory",
        "Public Finance",
        "Development Economics",
    ],
    "History": ["World History", "Ancient Civilizations", "Medieval Europe", "Modern Asia"],
    "English": ["Composition", "British Literature", "Creative Writing", "Shakespeare", "Poetry"],
}

FIRST_NAMES = [
    "Aarav",
    "Aisha",
    "Alice",
    "Ana",
    "Arjun",
    "Ben",
    "Carlos",
    "Chen",
    "Chloe",
    "Daniel",
    "Diya",
    "Elena",
    "Ethan",
    "Fatima",
    "Grace",
    "Hana",
    "Ishaan",
    "Ivan",
    "Jade",
    "James",
    "Kavya",
    "Leo",
    "Lina",
    "Lucas",
    "Maya",
    "Mei",
    "Mohammed",
    "Nina",
    "Noah",
    "Olivia",
    "Omar",
    "Priya",
    "Rahul",
    "Rosa",
    "Sara",
    "Tariq",
    "Tom",
    "Uma",
    "Victor",
    "Yuki",
    "Zara",
    "Zoe",
]
LAST_NAMES = [
    "Ahmed",
    "Banerjee",
    "Brown",
    "Chen",
    "Costa",
    "Das",
    "Dubois",
    "Evans",
    "Fischer",
    "Garcia",
    "Gupta",
    "Hassan",
    "Ito",
    "Iyer",
    "Jensen",
    "Kim",
    "Kowalski",
    "Kumar",
    "Lee",
    "Lopez",
    "Martin",
    "Mehta",
    "Meyer",
    "Murphy",
    "Nair",
    "Nguyen",
    "Novak",
    "Okafor",
    "Park",
    "Patel",
    "Reddy",
    "Rossi",
    "Sato",
    "Schmidt",
    "Silva",
    "Singh",
    "Smith",
    "Tanaka",
    "Wang",
    "Wilson",
    "Yilmaz",
    "Zhang",
]

N_STUDENTS = 420
SEMESTERS = ["Fall 2024", "Spring 2025", "Fall 2025"]  # Fall 2025 is in progress -> grade NULL
GRADES, GRADE_WEIGHTS = ["A", "B", "C", "D", "F"], [25, 35, 22, 10, 8]
UNASSIGNED_COURSES = {"Compilers", "Polymer Science"}  # courses with no instructor (NULL)


def build(db_path: Path = DB_PATH, seed: int = SEED) -> str:
    rng = random.Random(seed)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA_DDL)

    names = [f"{f} {last}" for f in FIRST_NAMES for last in LAST_NAMES]
    rng.shuffle(names)
    n_instructors = sum(d[3] for d in DEPARTMENTS)
    instructor_names, student_names = names[:n_instructors], names[n_instructors : n_instructors + N_STUDENTS]

    salaries = rng.sample(range(62_000, 186_000, 1_000), n_instructors)  # distinct -> no ties
    instructors_by_dept: dict[int, list[int]] = {}
    iid = 0
    for dept_id, (name, building, budget, n_instr, _w) in enumerate(DEPARTMENTS, start=1):
        conn.execute("INSERT INTO departments VALUES (?, ?, ?, ?)", (dept_id, name, building, float(budget)))
        for _ in range(n_instr):
            iid += 1
            conn.execute(
                "INSERT INTO instructors VALUES (?, ?, ?, ?, ?)",
                (iid, instructor_names[iid - 1], dept_id, float(salaries[iid - 1]), rng.randint(1998, 2024)),
            )
            instructors_by_dept.setdefault(dept_id, []).append(iid)

    gpas = [g / 1000 for g in rng.sample(range(2000, 4001), N_STUDENTS)]  # distinct -> no ties
    weights = [d[4] for d in DEPARTMENTS]
    student_dept = {}
    for sid in range(1, N_STUDENTS + 1):
        dept_id = rng.choices(range(1, len(DEPARTMENTS) + 1), weights=weights)[0]
        student_dept[sid] = dept_id
        conn.execute(
            "INSERT INTO students VALUES (?, ?, ?, ?, ?)",
            (sid, student_names[sid - 1], dept_id, rng.randint(2019, 2025), gpas[sid - 1]),
        )

    course_dept: dict[int, int] = {}
    cid = 0
    for dept_id, (dept_name, *_rest) in enumerate(DEPARTMENTS, start=1):
        for title in COURSES[dept_name]:
            cid += 1
            instructor = None if title in UNASSIGNED_COURSES else rng.choice(instructors_by_dept[dept_id])
            conn.execute(
                "INSERT INTO courses VALUES (?, ?, ?, ?, ?)",
                (cid, title, dept_id, rng.choices([2, 3, 4], weights=[2, 5, 3])[0], instructor),
            )
            course_dept[cid] = dept_id

    all_courses = list(course_dept)
    for sid in range(1, N_STUDENTS + 1):
        if rng.random() < 0.05:
            continue  # ~5% of students have no enrollments
        own = [c for c in all_courses if course_dept[c] == student_dept[sid]]
        other = [c for c in all_courses if course_dept[c] != student_dept[sid]]
        k = rng.randint(3, 7)
        k_own = min(len(own), round(k * 0.6))
        chosen = rng.sample(own, k_own) + rng.sample(other, k - k_own)
        for c in chosen:
            semester = rng.choice(SEMESTERS)
            grade = None if semester == "Fall 2025" else rng.choices(GRADES, weights=GRADE_WEIGHTS)[0]
            conn.execute("INSERT INTO enrollments VALUES (?, ?, ?, ?)", (sid, c, semester, grade))

    conn.commit()
    digest = content_hash(conn)
    conn.close()
    return digest


def content_hash(conn: sqlite3.Connection) -> str:
    """Hash of the logical content (independent of SQLite file layout)."""
    return hashlib.sha256("\n".join(conn.iterdump()).encode()).hexdigest()


def db_content_hash(db_path: Path = DB_PATH) -> str:
    conn = sqlite3.connect(db_path)
    try:
        return content_hash(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DB_PATH
    print(f"built {out} content_sha256={build(out)}")
