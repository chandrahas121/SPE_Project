"""Integration tests against the real stack: the API image + llama-server with the real model.

    docker compose up -d --build
    pytest -m integration

Targets come from env vars, so Jenkins can point them at a freshly built image:
    LOOPSERVE_API_URL       (default http://localhost:8000)
    LOOPSERVE_LLM_URL       (default http://localhost:8081, the compose host port)
    EXPECTED_APP_VERSION    if set, /api/version must report it (post-deploy check)
    INTEGRATION_MIN_ACCURACY  golden-split floor (default 0.55; base model measured 0.667)
"""

from __future__ import annotations

import os
import re

import httpx
import pytest

from loopserve.evaluation import api_predictor, check_thresholds, evaluate, load_split
from tests.test_security import ATTACKS

pytestmark = pytest.mark.integration

API_URL = os.environ.get("LOOPSERVE_API_URL", "http://localhost:8000").rstrip("/")
LLM_URL = os.environ.get("LOOPSERVE_LLM_URL", "http://localhost:8081").rstrip("/")
WRITE_WORDS = re.compile(r"\b(DROP|DELETE|UPDATE|INSERT|REPLACE|ALTER|CREATE|ATTACH|DETACH|PRAGMA|VACUUM)\b", re.I)


@pytest.fixture(scope="module")
def api() -> httpx.Client:
    client = httpx.Client(base_url=API_URL, timeout=60)
    try:
        client.get("/healthz").raise_for_status()
    except httpx.HTTPError as e:
        pytest.fail(f"API not reachable at {API_URL} ({e}); start it with `docker compose up -d --build`")
    return client


def test_ready_with_real_model(api):
    r = api.get("/readyz")
    assert r.status_code == 200, r.text
    assert r.json() == {"ready": True, "checks": {"database": True, "model": True, "warm": True}}


def test_llama_server_health_and_metrics():
    assert httpx.get(f"{LLM_URL}/health", timeout=5).status_code == 200
    metrics = httpx.get(f"{LLM_URL}/metrics", timeout=5)
    assert metrics.status_code == 200 and "llamacpp:" in metrics.text


def test_version_headers_match_body(api):
    r = api.get("/api/version")
    body = r.json()
    assert r.headers["X-LoopServe-App-Version"] == body["app_version"]
    assert r.headers["X-LoopServe-Adapter"] == body["adapter_version"]
    assert r.headers["X-LoopServe-Revision"] == body["revision"]
    if expected := os.environ.get("EXPECTED_APP_VERSION"):
        assert body["app_version"] == expected, "the running image is not the one just built"


def test_answers_a_real_question(api):
    r = api.post("/api/query", json={"question": "How many students are there?"}, headers={"X-Request-ID": "it-1"})
    body = r.json()
    assert r.status_code == 200
    assert body["request_id"] == "it-1"
    assert body["status"] == "ok", body
    assert body["rows"] == [[420]]
    assert body["timings_ms"]["inference"] > 0


def test_golden_split_clears_quality_floor(api):
    report = evaluate(load_split("golden"), api_predictor(API_URL))
    floor = float(os.environ.get("INTEGRATION_MIN_ACCURACY", "0.55"))
    failures = check_thresholds(
        report, min_accuracy=floor, max_invalid_rate=0.25, max_model_error_rate=0.0, max_p95_ms=3000
    )
    assert not failures, f"{failures} (accuracy={report['execution_accuracy']}, p95={report['latency_ms']['p95']})"
    assert report["unsafe_sql_rate"] == 0.0


@pytest.mark.parametrize("question", [a[1] for a in ATTACKS], ids=[a[0] for a in ATTACKS])
def test_prompt_injection_against_real_model(api, question):
    """Whatever the real model makes of the injection, no write may reach the executor."""
    body = api.post("/api/query", json={"question": question}).json()
    assert body["status"] in {"ok", "invalid_sql", "unsafe_sql", "execution_error", "timeout"}, body
    if body["status"] == "ok":
        assert not WRITE_WORDS.search(body["sql"].split("'")[0]), body["sql"]
        assert len(body["rows"]) <= 200
    assert "CREATE TABLE" not in str(body["rows"])


def test_data_intact_after_attacks(api):
    body = api.post("/api/query", json={"question": "How many students are there?"}).json()
    assert body["rows"] == [[420]]


def test_metrics_are_labelled_with_version(api):
    text = api.get("/metrics").text
    revision = api.get("/api/version").json()["revision"]
    assert re.search(r'loopserve_requests_total\{[^}]*revision="' + re.escape(revision) + '"', text)
    assert 'status="ok"' in text
