"""Evaluation harness: predictors against fake servers, edge cases, and the CLI used as a quality gate.

The CLI's exit code is what Jenkins and the canary AnalysisTemplate act on, so every
flag that can flip it is tested here.
"""

from __future__ import annotations

import json

import httpx
import pytest

from loopserve import evaluation as ev
from loopserve.evaluation import (
    Prediction,
    _pct,
    api_predictor,
    check_thresholds,
    evaluate,
    llama_predictor,
    load_split,
    run_sql_locally,
)

# ---- splits and local execution ---------------------------------------------


def test_load_split_by_name_and_by_path(tmp_path):
    golden = load_split("golden")
    assert len(golden) == 30
    path = tmp_path / "mini.jsonl"
    path.write_text(json.dumps(golden[0]) + "\n", encoding="utf-8")
    assert load_split(str(path)) == [golden[0]]


@pytest.mark.parametrize(
    ("sql", "status"),
    [
        ("SELECT COUNT(*) FROM departments", "ok"),
        ("DROP TABLE students", "unsafe_sql"),
        ("SELECT nope FROM students", "invalid_sql"),
        ("SELECT name FROM students WHERE gpa > 'x' + abs(-9223372036854775808)", "execution_error"),
        ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c", "timeout"),
    ],
)
def test_run_sql_locally_statuses(sql, status, db_path, monkeypatch):
    if status == "timeout":  # keep the runaway query short
        real = ev.execute_readonly
        monkeypatch.setattr(
            ev, "execute_readonly", lambda s, p, max_rows: real(s, p, timeout_ms=100, max_rows=max_rows)
        )
    got, rows, err = run_sql_locally(sql, db_path)
    assert got == status
    assert (rows is not None) == (status == "ok")
    assert (err is None) == (status == "ok")


# ---- api_predictor ------------------------------------------------------------


def _api(handler):
    return api_predictor("http://api:8000/", transport=httpx.MockTransport(handler))


def test_api_predictor_ok_returns_rows():
    def handler(request):
        assert request.url.path == "/api/query"
        assert json.loads(request.content) == {"question": "q"}
        return httpx.Response(200, json={"status": "ok", "sql": "SELECT 1", "rows": [[1]], "error": None})

    p = _api(handler)("q")
    assert (p.status, p.sql, p.rows, p.error) == ("ok", "SELECT 1", [[1]], None)
    assert p.latency_ms >= 0


def test_api_predictor_drops_rows_for_non_ok_status():
    body = {"status": "invalid_sql", "sql": "SELECT nope", "rows": [], "error": "unknown column"}
    p = _api(lambda r: httpx.Response(200, json=body))("q")
    assert (p.status, p.rows, p.error) == ("invalid_sql", None, "unknown column")


def test_api_predictor_passes_through_503_model_error():
    body = {"status": "model_error", "sql": None, "rows": [], "error": "connection refused"}
    p = _api(lambda r: httpx.Response(503, json=body))("q")
    assert p.status == "model_error"


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(lambda r: httpx.Response(502, text="<html>bad gateway</html>"), id="non-json"),
        pytest.param(lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused")), id="refused"),
        pytest.param(lambda r: httpx.Response(200, json={}), id="missing-status"),
    ],
)
def test_api_predictor_failures_count_as_model_error(handler):
    p = _api(handler)("q")
    assert p.status == "model_error"
    assert p.rows is None


# ---- llama_predictor ----------------------------------------------------------


def test_llama_predictor_executes_extracted_sql_locally(db_path):
    def handler(request):
        content = "Here you go:\n```sql\nSELECT COUNT(*) FROM departments;\n```"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    p = llama_predictor("http://llm:8080", db_path, transport=httpx.MockTransport(handler))("q")
    assert (p.status, p.sql, p.rows) == ("ok", "SELECT COUNT(*) FROM departments", [[8]])


def test_llama_predictor_server_down_is_model_error(db_path):
    p = llama_predictor("http://llm:8080", db_path, transport=httpx.MockTransport(lambda r: httpx.Response(500)))("q")
    assert p.status == "model_error"


# ---- report edge cases --------------------------------------------------------


def test_percentile_edge_cases():
    assert _pct([], 95) == 0.0
    assert _pct([42.0], 95) == 42.0
    assert _pct([float(i) for i in range(1, 101)], 50) == pytest.approx(50.5)


def test_empty_example_list_gives_zeroed_report(db_path):
    report = evaluate([], lambda q: Prediction(None, "ok", [], 0.0), db_path)
    assert report["n"] == 0
    assert report["execution_accuracy"] is None
    assert report["invalid_sql_rate"] == 0.0
    assert report["latency_ms"] == {"p50": 0.0, "p95": 0.0, "mean": 0.0}
    assert check_thresholds(report, min_accuracy=0.5) == ["execution_accuracy 0.000 < 0.5"]


def test_unseen_template_accuracy_is_split_out(db_path):
    exs = [
        {"question": "a", "sql": "SELECT COUNT(*) FROM students", "unseen_template": False},
        {"question": "b", "sql": "SELECT COUNT(*) FROM departments", "unseen_template": True},
    ]
    answers = {"a": [[420]], "b": [[999]]}
    report = evaluate(exs, lambda q: Prediction("SELECT 1", "ok", answers[q], 1.0), db_path)
    assert report["accuracy_seen_templates"] == 1.0
    assert report["accuracy_unseen_templates"] == 0.0


def test_progress_goes_to_stderr(db_path, capsys):
    ex = [{"question": "q", "sql": "SELECT COUNT(*) FROM students"}]
    evaluate(ex, lambda q: Prediction("SELECT COUNT(*) FROM students", "ok", [[420]], 1.0), db_path, progress=True)
    captured = capsys.readouterr()
    assert "[  1/1] ✓ ok" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"max_p95_ms": 100}, "p95 latency 500.0 ms > 100 ms"),
        ({"max_invalid_rate": 0.1}, "invalid_sql_rate 0.200 > 0.1"),
        ({"max_model_error_rate": 0.0}, "model_error_rate 0.100 > 0.0"),
        ({"baseline": {"execution_accuracy": 0.9}, "max_accuracy_drop": 0.05}, "dropped more than 0.05"),
    ],
)
def test_each_threshold_reports_its_own_failure(kwargs, expected):
    report = {
        "execution_accuracy": 0.7,
        "invalid_sql_rate": 0.2,
        "model_error_rate": 0.1,
        "latency_ms": {"p95": 500.0},
    }
    failures = check_thresholds(report, **kwargs)
    assert len(failures) == 1 and expected in failures[0]


def test_baseline_without_drop_tolerance_is_ignored():
    report = {"execution_accuracy": 0.1, "invalid_sql_rate": 0, "model_error_rate": 0, "latency_ms": {"p95": 1}}
    assert check_thresholds(report, baseline={"execution_accuracy": 0.9}) == []


# ---- CLI ----------------------------------------------------------------------


@pytest.fixture
def fake_api(monkeypatch, splits):
    """Replace the HTTP predictor with one that answers the first `n_correct` golden questions correctly."""
    gold = {e["question"]: e["sql"] for e in splits["golden"]}
    state = {"n_correct": len(gold), "urls": []}

    def factory(url, *a, **k):
        state["urls"].append(url)
        ordered = list(gold)

        def predict(q):
            if ordered.index(q) < state["n_correct"]:
                return ev.predictor_from_completion_fn(lambda _q: (gold[q], 10.0))(q)
            return Prediction("SELECT nope", "invalid_sql", None, 10.0, "unknown column")

        return predict

    monkeypatch.setattr(ev, "api_predictor", factory)
    return state


def test_cli_writes_report_and_passes_gate(fake_api, tmp_path, capsys):
    out = tmp_path / "nested" / "golden.json"
    code = ev.main(
        ["--split", "golden", "--url", "http://canary:8000", "--out", str(out), "--quiet", "--min-accuracy", "0.9"]
    )
    assert code == 0
    assert fake_api["urls"] == ["http://canary:8000"]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["n"] == 30 and report["execution_accuracy"] == 1.0
    assert report["meta"]["split"] == "golden" and report["meta"]["target"] == "api"
    stdout = capsys.readouterr().out
    assert "execution accuracy  1.0" in stdout and "GATE PASSED" in stdout


def test_cli_fails_gate_with_exit_code_1(fake_api, capsys):
    fake_api["n_correct"] = 15
    code = ev.main(["--split", "golden", "--quiet", "--min-accuracy", "0.6", "--max-invalid-rate", "0.15"])
    assert code == 1
    stdout = capsys.readouterr().out
    assert "GATE FAILED" in stdout
    assert "execution_accuracy 0.500 < 0.6" in stdout
    assert "invalid_sql_rate 0.500 > 0.15" in stdout


def test_cli_baseline_report_regression(fake_api, tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"execution_accuracy": 0.8}), encoding="utf-8")
    fake_api["n_correct"] = 21  # 0.7: more than 2 points below 0.8
    args = ["--split", "golden", "--quiet", "--baseline-report", str(baseline), "--max-accuracy-drop", "0.02"]
    assert ev.main(args) == 1
    assert "dropped more than 0.02 below 0.800" in capsys.readouterr().out
    fake_api["n_correct"] = 24  # exactly 0.8
    assert ev.main(args) == 0


def test_cli_limit_and_no_thresholds(fake_api, tmp_path, capsys):
    out = tmp_path / "r.json"
    assert ev.main(["--split", "golden", "--limit", "5", "--quiet", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["n"] == 5
    assert "GATE" not in capsys.readouterr().out


def test_cli_llm_target_uses_llama_predictor(monkeypatch, db_path):
    seen = {}

    def factory(url, db, **k):
        seen["url"], seen["db"] = url, db
        return lambda q: Prediction(None, "model_error", None, 0.0, "down")

    monkeypatch.setattr(ev, "llama_predictor", factory)
    code = ev.main(["--split", "golden", "--limit", "2", "--target", "llm", "--quiet", "--max-model-error-rate", "0.1"])
    assert code == 1
    assert seen == {"url": "http://localhost:8081", "db": db_path}  # default port matches compose


def test_cli_rejects_unknown_target():
    with pytest.raises(SystemExit) as exc:
        ev.main(["--target", "vllm"])
    assert exc.value.code == 2


# ---- which revision answered (canary analysis) ---------------------------------------------------


def test_api_predictor_records_the_serving_revision():
    body = {"status": "ok", "sql": "SELECT 1", "rows": [[1]], "served_by": {"revision": "canary1"}}
    assert _api(lambda r: httpx.Response(200, json=body))("q").served_revision == "canary1"
    header_only = {"status": "ok", "sql": "SELECT 1", "rows": [[1]]}
    resp = httpx.Response(200, json=header_only, headers={"X-LoopServe-Revision": "fromheader"})
    assert _api(lambda r: resp)("q").served_revision == "fromheader"
    assert _api(lambda r: httpx.Response(200, json=header_only))("q").served_revision is None


def test_evaluate_counts_answers_per_revision(db_path, splits):
    examples = splits["golden"][:4]
    revisions = iter(["stable", "canary", "canary", None])

    def predict(q):
        return Prediction("SELECT 1", "invalid_sql", None, 1.0, "x", next(revisions))

    assert ev.evaluate(examples, predict, db_path)["served_revisions"] == {"stable": 1, "canary": 2}


@pytest.mark.parametrize(
    ("served", "passes"),
    [({"canary": 30}, True), ({"canary": 25, "stable": 5}, False), ({}, False)],
)
def test_expect_revision_fails_when_any_answer_came_from_elsewhere(served, passes):
    report = {"execution_accuracy": 1.0, "served_revisions": served}
    failures = check_thresholds(report, expect_revision="canary")
    assert (failures == []) is passes
    if not passes:
        assert "expected only canary" in failures[0]


def test_wait_for_revision_polls_until_the_service_switches():
    answers = iter(["stable", "stable", "canary"])
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"revision": next(answers)})

    seen = ev.wait_for_revision(
        "http://canary:8000", "canary", timeout_s=60, transport=httpx.MockTransport(handler), sleep=lambda s: None
    )
    assert seen == "canary" and calls == ["/api/version"] * 3


def test_wait_for_revision_gives_up_and_survives_errors():
    t = [0.0]

    def handler(request):
        raise httpx.ConnectError("no endpoints")

    seen = ev.wait_for_revision(
        "http://canary:8000",
        "canary",
        timeout_s=10,
        interval_s=5,
        transport=httpx.MockTransport(handler),
        clock=lambda: t[0],
        sleep=lambda s: t.__setitem__(0, t[0] + s),
    )
    assert seen is None and t[0] == 10


def test_cli_waits_for_the_canary_then_checks_every_answer(fake_api, monkeypatch, capsys):
    waited = []
    monkeypatch.setattr(ev, "wait_for_revision", lambda url, rev, timeout_s: waited.append((url, rev)) or rev)
    args = ["--split", "golden", "--quiet", "--url", "http://canary:8000"]
    # fake_api's predictions carry no revision, so the identity check must fail closed.
    assert ev.main([*args, "--expect-revision", "abc", "--wait-for-revision", "30"]) == 1
    assert waited == [("http://canary:8000", "abc")]
    assert "expected only abc" in capsys.readouterr().out


def test_cli_fails_fast_when_the_canary_never_serves(monkeypatch, capsys):
    monkeypatch.setattr(ev, "wait_for_revision", lambda url, rev, timeout_s: "stable")
    code = ev.main(["--split", "golden", "--expect-revision", "abc", "--wait-for-revision", "30", "--quiet"])
    assert code == 1
    assert "still serves revision stable, not abc" in capsys.readouterr().out


def test_cli_passes_when_the_canary_answers_everything(monkeypatch, splits, capsys):
    gold = {e["question"]: e["sql"] for e in splits["golden"]}

    def factory(url, *a, **k):
        def predict(q):
            p = ev.predictor_from_completion_fn(lambda _q: (gold[q], 10.0))(q)
            p.served_revision = "abc"
            return p

        return predict

    monkeypatch.setattr(ev, "api_predictor", factory)
    assert ev.main(["--split", "golden", "--quiet", "--expect-revision", "abc", "--min-accuracy", "0.9"]) == 0
    out = capsys.readouterr().out
    assert "served by           abc=30" in out and "GATE PASSED" in out


def test_cli_rejects_expect_revision_for_the_llm_target():
    with pytest.raises(SystemExit):
        ev.main(["--target", "llm", "--expect-revision", "abc"])
