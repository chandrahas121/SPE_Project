"""API contract: the OpenAPI schema and the response body shape for every status.

The UI, the evaluation CLI and the canary analysis Job all parse these responses.
A change here is a breaking change for them, so the schema is pinned by a snapshot.
If you change the API on purpose, refresh it and commit the diff:

    UPDATE_SNAPSHOTS=1 pytest tests/test_contract.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loopserve.api import create_app
from loopserve.config import Settings
from loopserve.llm import FakeLLMClient, LLMError

SNAPSHOT = Path(__file__).parent / "snapshots" / "openapi.json"

RESPONSE_KEYS = {
    "request_id",
    "question",
    "status",
    "error",
    "sql",
    "columns",
    "rows",
    "truncated",
    "repaired",
    "timings_ms",
    "served_by",
}
TIMING_KEYS = {"inference", "validation", "execution", "total"}
SERVED_BY_KEYS = {"app_version", "model_name", "adapter_version", "revision", "pod"}
VERSION_HEADERS = ("X-LoopServe-App-Version", "X-LoopServe-Adapter", "X-LoopServe-Revision", "X-Request-ID")


def _settings(**kw) -> Settings:
    return Settings(llm_backend="fake", app_version="contract", sql_timeout_ms=200, **kw)


def test_openapi_schema_matches_snapshot():
    schema = create_app(_settings(), FakeLLMClient()).openapi()
    rendered = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_SNAPSHOTS") == "1" or not SNAPSHOT.exists():
        SNAPSHOT.write_text(rendered, encoding="utf-8", newline="\n")
    assert rendered == SNAPSHOT.read_text(encoding="utf-8"), "API schema changed: see module docstring"


def test_public_routes_are_exactly_these():
    paths = set(create_app(_settings(), FakeLLMClient()).openapi()["paths"])
    assert paths == {"/healthz", "/readyz", "/api/version", "/api/query"}


class _Broken(FakeLLMClient):
    def generate(self, question):
        raise LLMError("down")


CASES = {
    "ok": ({"q": "SELECT COUNT(*) FROM students"}, {}, 200),
    "invalid_sql": ({"q": "SELECT nope FROM students"}, {}, 200),
    "unsafe_sql": ({"q": "DROP TABLE students"}, {}, 200),
    "execution_error": ({"q": "SELECT name FROM students WHERE abs(-9223372036854775808)"}, {}, 200),
    "timeout": (
        {"q": "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c"},
        {},
        200,
    ),
    "model_error": (None, {}, 503),
    "injected_fault": ({"q": "SELECT 1"}, {"fault_error_rate": 1.0}, 500),
}


@pytest.mark.parametrize("case", CASES)
def test_every_status_has_the_same_body_shape(case):
    answers, overrides, http_status = CASES[case]
    llm = _Broken() if answers is None else FakeLLMClient({"contract question": answers["q"]})
    client = TestClient(create_app(_settings(**overrides), llm))
    r = client.post("/api/query", json={"question": "contract question"})

    assert r.status_code == http_status
    body = r.json()
    assert set(body) == RESPONSE_KEYS
    assert set(body["timings_ms"]) == TIMING_KEYS
    assert set(body["served_by"]) == SERVED_BY_KEYS
    expected_status = "model_error" if case == "injected_fault" else case
    assert body["status"] == expected_status
    assert isinstance(body["rows"], list) and isinstance(body["columns"], list)
    assert (body["error"] is None) == (expected_status == "ok")
    for h in VERSION_HEADERS:
        assert h in r.headers
    assert r.headers["X-Request-ID"] == body["request_id"]


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/api/version", "/metrics", "/"])
def test_version_headers_on_every_route(path):
    r = TestClient(create_app(_settings(revision="rev9"), FakeLLMClient())).get(path)
    assert r.status_code == 200
    assert r.headers["X-LoopServe-Revision"] == "rev9"
    assert r.headers["X-LoopServe-App-Version"] == "contract"


def test_version_endpoint_shape():
    body = TestClient(create_app(_settings(), FakeLLMClient())).get("/api/version").json()
    assert set(body) == SERVED_BY_KEYS | {"schema_version"}
    assert len(body["schema_version"]) == 12
