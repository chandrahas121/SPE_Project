"""Model evaluation: library + CLI.

Used in three places, always with the same metric definitions:
  1. baseline / ad-hoc runs            (CLI, --target llm or api)
  2. the offline gate after training   (train/ calls evaluate() with a HF predictor)
  3. the canary analysis Job           (CLI against the canary Service, --golden)

    python -m loopserve.evaluation --split test --target api --url http://localhost:8000 \
        --out reports/baseline.json
    python -m loopserve.evaluation --split golden --target api --url http://loopserve-canary \
        --min-accuracy 0.6 --max-invalid-rate 0.15          # exit code 1 if a check fails
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loopserve.config import DEFAULT_DB_PATH
from loopserve.executor import QueryError, QueryTimeout, execute_readonly
from loopserve.prompts import extract_sql
from loopserve.scoring import has_top_level_order_by, normalize_sql, results_match
from loopserve.sql_guard import validate_sql

SPLIT_DIR = DEFAULT_DB_PATH.parent / "splits"


@dataclass
class Prediction:
    """What a system under test returned for one question."""

    sql: str | None
    status: str  # ok | invalid_sql | unsafe_sql | execution_error | timeout | model_error
    rows: list[list[Any]] | None
    latency_ms: float
    error: str | None = None


Predictor = Callable[[str], Prediction]


def load_split(name: str) -> list[dict]:
    path = Path(name) if name.endswith(".jsonl") else SPLIT_DIR / f"{name}.jsonl"
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def run_sql_locally(sql: str, db_path: Path, max_rows: int = 200) -> tuple[str, list | None, str | None]:
    guard = validate_sql(sql)
    if not guard.ok:
        return ("unsafe_sql" if guard.category == "unsafe" else "invalid_sql"), None, guard.reason
    try:
        return "ok", execute_readonly(sql, db_path, max_rows=max_rows).rows, None
    except QueryTimeout as e:
        return "timeout", None, str(e)
    except QueryError as e:
        return "execution_error", None, str(e)


def predictor_from_completion_fn(
    complete: Callable[[str], tuple[str, float]], db_path: Path = DEFAULT_DB_PATH
) -> Predictor:
    """Wrap any ``question -> (raw completion, latency_ms)`` function (llama-server, HF model, ...)."""

    def predict(question: str) -> Prediction:
        try:
            text, latency_ms = complete(question)
        except Exception as e:  # noqa: BLE001 - any backend failure counts as model_error
            return Prediction(None, "model_error", None, 0.0, str(e))
        sql = extract_sql(text)
        status, rows, err = run_sql_locally(sql, db_path)
        return Prediction(sql, status, rows, latency_ms, err)

    return predict


def api_predictor(base_url: str, timeout_s: float = 120.0, *, transport=None) -> Predictor:
    import httpx

    client = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport)

    def predict(question: str) -> Prediction:
        t0 = time.perf_counter()
        try:
            r = client.post("/api/query", json={"question": question})
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            return Prediction(None, "model_error", None, (time.perf_counter() - t0) * 1000, str(e))
        latency = (time.perf_counter() - t0) * 1000
        rows = body.get("rows") if body.get("status") == "ok" else None
        return Prediction(body.get("sql"), body.get("status", "model_error"), rows, latency, body.get("error"))

    return predict


def llama_predictor(llm_url: str, db_path: Path = DEFAULT_DB_PATH, *, transport=None) -> Predictor:
    from loopserve.llm import LlamaServerClient

    client = LlamaServerClient(llm_url, transport=transport)

    def complete(question: str) -> tuple[str, float]:
        c = client.generate(question)
        return c.text, c.latency_ms

    return predictor_from_completion_fn(complete, db_path)


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[int(q) - 1]


def evaluate(
    examples: list[dict],
    predict: Predictor,
    db_path: Path = DEFAULT_DB_PATH,
    *,
    progress: bool = False,
) -> dict:
    """Score ``predict`` on ``examples``. Returns a JSON-serialisable report."""
    per_example, latencies = [], []
    by_cat: dict[str, list[bool]] = defaultdict(list)
    status_counts: dict[str, int] = defaultdict(int)
    correct_seen, correct_unseen = [], []
    exact = 0

    for i, ex in enumerate(examples, 1):
        gold_rows = execute_readonly(ex["sql"], db_path).rows
        pred = predict(ex["question"])
        ok = pred.status == "ok" and pred.rows is not None
        correct = ok and results_match(pred.rows, gold_rows, ordered=has_top_level_order_by(ex["sql"]))
        if pred.sql and normalize_sql(pred.sql) == normalize_sql(ex["sql"]):
            exact += 1
        status_counts[pred.status] += 1
        by_cat[ex.get("category", "all")].append(correct)
        (correct_unseen if ex.get("unseen_template") else correct_seen).append(correct)
        if pred.status != "model_error":
            latencies.append(pred.latency_ms)
        per_example.append(
            {
                "id": ex.get("id"),
                "question": ex["question"],
                "gold_sql": ex["sql"],
                "pred_sql": pred.sql,
                "status": pred.status,
                "correct": correct,
                "error": pred.error,
                "latency_ms": round(pred.latency_ms, 1),
            }
        )
        if progress:
            mark = "✓" if correct else "✗"
            print(f"[{i:3d}/{len(examples)}] {mark} {pred.status:15s} {ex['question'][:70]}", file=sys.stderr)

    n = len(examples)

    def rate(*statuses: str) -> float:
        return round(sum(status_counts[s] for s in statuses) / n, 4) if n else 0.0

    def acc(xs: list[bool]) -> float | None:
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "n": n,
        "execution_accuracy": acc([e["correct"] for e in per_example]),
        "accuracy_seen_templates": acc(correct_seen),
        "accuracy_unseen_templates": acc(correct_unseen),
        "exact_match": round(exact / n, 4) if n else 0.0,
        "valid_sql_rate": rate("ok"),
        "invalid_sql_rate": rate("invalid_sql", "execution_error", "timeout"),
        "unsafe_sql_rate": rate("unsafe_sql"),
        "model_error_rate": rate("model_error"),
        "latency_ms": {
            "p50": round(_pct(latencies, 50), 1),
            "p95": round(_pct(latencies, 95), 1),
            "mean": round(statistics.fmean(latencies), 1) if latencies else 0.0,
        },
        "accuracy_by_category": {k: acc(v) for k, v in sorted(by_cat.items())},
        "status_counts": dict(status_counts),
        "examples": per_example,
    }


def check_thresholds(
    report: dict,
    *,
    min_accuracy: float | None = None,
    max_invalid_rate: float | None = None,
    max_p95_ms: float | None = None,
    max_model_error_rate: float | None = None,
    baseline: dict | None = None,
    max_accuracy_drop: float | None = None,
) -> list[str]:
    """Return human-readable descriptions of every failed check (empty = pass)."""
    failures = []
    accuracy = report["execution_accuracy"] or 0.0
    if min_accuracy is not None and accuracy < min_accuracy:
        failures.append(f"execution_accuracy {accuracy:.3f} < {min_accuracy}")
    if max_invalid_rate is not None and report["invalid_sql_rate"] > max_invalid_rate:
        failures.append(f"invalid_sql_rate {report['invalid_sql_rate']:.3f} > {max_invalid_rate}")
    if max_p95_ms is not None and report["latency_ms"]["p95"] > max_p95_ms:
        failures.append(f"p95 latency {report['latency_ms']['p95']} ms > {max_p95_ms} ms")
    if max_model_error_rate is not None and report["model_error_rate"] > max_model_error_rate:
        failures.append(f"model_error_rate {report['model_error_rate']:.3f} > {max_model_error_rate}")
    if baseline is not None and max_accuracy_drop is not None:
        base = baseline["execution_accuracy"] or 0.0
        if accuracy < base - max_accuracy_drop:
            failures.append(f"execution_accuracy {accuracy:.3f} dropped more than {max_accuracy_drop} below {base:.3f}")
    return failures


def summary(report: dict) -> str:
    lines = [
        f"examples            {report['n']}",
        f"execution accuracy  {report['execution_accuracy']}",
        f"  seen templates    {report['accuracy_seen_templates']}",
        f"  unseen templates  {report['accuracy_unseen_templates']}",
        f"exact match         {report['exact_match']}",
        f"invalid SQL rate    {report['invalid_sql_rate']}",
        f"unsafe SQL rate     {report['unsafe_sql_rate']}",
        f"model error rate    {report['model_error_rate']}",
        f"latency p50 / p95   {report['latency_ms']['p50']} / {report['latency_ms']['p95']} ms",
        "by category         " + ", ".join(f"{k}={v}" for k, v in report["accuracy_by_category"].items()),
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--split", default="test", help="train|dev|test|golden or a path to a .jsonl file")
    p.add_argument("--target", choices=("api", "llm"), default="api")
    p.add_argument("--url", default="http://localhost:8000", help="API base URL (target=api)")
    p.add_argument("--llm-url", default="http://localhost:8081", help="llama-server URL (target=llm)")
    p.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    p.add_argument("--limit", type=int, default=None, help="evaluate only the first N examples")
    p.add_argument("--out", type=Path, default=None, help="write the full JSON report here")
    p.add_argument("--min-accuracy", type=float)
    p.add_argument("--max-invalid-rate", type=float)
    p.add_argument("--max-p95-ms", type=float)
    p.add_argument("--max-model-error-rate", type=float)
    p.add_argument("--baseline-report", type=Path, help="compare against this earlier report")
    p.add_argument("--max-accuracy-drop", type=float)
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args(argv)

    examples = load_split(args.split)[: args.limit]
    predict = api_predictor(args.url) if args.target == "api" else llama_predictor(args.llm_url, args.db)
    report = evaluate(examples, predict, args.db, progress=not args.quiet)
    report["meta"] = {"split": args.split, "target": args.target, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(summary(report))

    baseline = json.loads(args.baseline_report.read_text(encoding="utf-8")) if args.baseline_report else None
    failures = check_thresholds(
        report,
        min_accuracy=args.min_accuracy,
        max_invalid_rate=args.max_invalid_rate,
        max_p95_ms=args.max_p95_ms,
        max_model_error_rate=args.max_model_error_rate,
        baseline=baseline,
        max_accuracy_drop=args.max_accuracy_drop,
    )
    if failures:
        print("GATE FAILED:\n  " + "\n  ".join(failures))
        return 1
    print(
        "GATE PASSED"
        if any(
            v is not None
            for v in (args.min_accuracy, args.max_invalid_rate, args.max_p95_ms, args.max_model_error_rate, baseline)
        )
        else ""
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
