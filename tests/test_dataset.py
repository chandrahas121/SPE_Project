"""Dataset integrity checks. These run in CI so a bad data change can't ship."""

from __future__ import annotations

import hashlib
import json

from loopserve.executor import execute_readonly
from loopserve.schema import schema_version
from loopserve.scoring import normalize_sql
from loopserve.sql_guard import validate_sql
from scripts.build_db import db_content_hash
from tests.conftest import DATA_DIR

MANIFEST = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8"))


def _norm_q(q: str) -> str:
    return " ".join(q.lower().split())


def test_manifest_matches_files(db_path):
    assert MANIFEST["schema_version"] == schema_version(), "schema changed: regenerate data + bump version"
    assert MANIFEST["db_content_sha256"] == db_content_hash(db_path), "database content drifted"
    for _name, info in MANIFEST["splits"].items():
        path = DATA_DIR / info["file"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == info["sha256"], f"{path} changed"


def test_no_leakage_between_train_and_eval(splits):
    train_q = {_norm_q(r["question"]) for r in splits["train"]}
    train_sql = {normalize_sql(r["sql"]) for r in splits["train"]}
    for split in ("dev", "test", "golden"):
        for r in splits[split]:
            assert _norm_q(r["question"]) not in train_q, f"{split} question leaked: {r['question']}"
            assert normalize_sql(r["sql"]) not in train_sql, f"{split} query leaked: {r['sql']}"


def test_golden_is_subset_of_test(splits):
    test_ids = {r["id"] for r in splits["test"]}
    assert {r["id"] for r in splits["golden"]} <= test_ids


def test_unseen_templates_only_in_test(splits):
    unseen = {r["template"] for r in splits["test"] if r["unseen_template"]}
    assert unseen, "expected some held-out templates"
    for split in ("train", "dev"):
        assert not unseen & {r["template"] for r in splits[split]}


def test_every_gold_query_is_safe_and_executes(splits, db_path):
    for split in ("train", "dev", "test"):
        for r in splits[split]:
            guard = validate_sql(r["sql"])
            assert guard.ok, f"{r['id']}: {guard.reason}"
            res = execute_readonly(r["sql"], db_path)
            assert res.rows and not res.truncated, f"{r['id']} returned no/too many rows"
