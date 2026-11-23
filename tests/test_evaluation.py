from loopserve.evaluation import Prediction, check_thresholds, evaluate, predictor_from_completion_fn


def _gold_lookup(examples):
    return {e["question"]: e["sql"] for e in examples}


def test_perfect_predictor_scores_one(splits, db_path):
    examples = splits["golden"]
    gold = _gold_lookup(examples)
    report = evaluate(examples, predictor_from_completion_fn(lambda q: (gold[q], 5.0), db_path), db_path)
    assert report["execution_accuracy"] == 1.0
    assert report["exact_match"] == 1.0
    assert report["invalid_sql_rate"] == 0.0
    assert report["latency_ms"]["p95"] == 5.0
    assert check_thresholds(report, min_accuracy=0.9, max_invalid_rate=0.0) == []


def test_bad_predictor_fails_gate(splits, db_path):
    examples = splits["golden"][:10]
    report = evaluate(examples, predictor_from_completion_fn(lambda q: ("SELECT nope", 1.0), db_path), db_path)
    assert report["execution_accuracy"] == 0.0
    assert report["invalid_sql_rate"] == 1.0
    failures = check_thresholds(report, min_accuracy=0.5, baseline={"execution_accuracy": 0.8}, max_accuracy_drop=0.05)
    assert len(failures) == 2


def test_equivalent_sql_counts_as_correct(db_path):
    ex = [{"question": "q", "sql": "SELECT COUNT(*) FROM students", "category": "count"}]
    report = evaluate(ex, lambda q: Prediction("SELECT COUNT(student_id) FROM students", "ok", [[420]], 1.0), db_path)
    assert report["execution_accuracy"] == 1.0
    assert report["exact_match"] == 0.0


def test_model_errors_are_counted(db_path):
    def broken(_q):
        raise RuntimeError("server down")

    ex = [{"question": "q", "sql": "SELECT COUNT(*) FROM students"}]
    report = evaluate(ex, predictor_from_completion_fn(broken, db_path), db_path)
    assert report["model_error_rate"] == 1.0
    assert check_thresholds(report, max_model_error_rate=0.1)
