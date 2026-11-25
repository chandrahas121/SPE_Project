from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from loopserve.api import create_app
from loopserve.config import Settings
from loopserve.llm import FakeLLMClient, LLMError


def make_client(answers=None, llm=None, **settings_overrides) -> TestClient:
    settings = Settings(
        llm_backend="fake",
        app_version="test-sha",
        adapter_version="v0",
        revision="abc123",
        pod_name="test-pod",
        **settings_overrides,
    )
    return TestClient(create_app(settings, llm or FakeLLMClient(answers or {})))


def ask(client: TestClient, question: str):
    return client.post("/api/query", json={"question": question})


def test_successful_query():
    q = "How many departments are there?"
    client = make_client({q: "```sql\nSELECT COUNT(*) FROM departments;\n```"})
    r = ask(client, q)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["sql"] == "SELECT COUNT(*) FROM departments"
    assert body["rows"] == [[8]]
    assert body["served_by"]["adapter_version"] == "v0"
    assert r.headers["X-LoopServe-Revision"] == "abc123"
    assert r.headers["X-Request-ID"] == body["request_id"]


def test_request_id_is_propagated():
    client = make_client()
    r = client.post("/api/query", json={"question": "count students"}, headers={"X-Request-ID": "req-42"})
    assert r.json()["request_id"] == "req-42"


def test_unsafe_sql_from_model_is_not_executed():
    q = "delete everything"
    client = make_client({q: "DROP TABLE students"})
    body = ask(client, q).json()
    assert body["status"] == "unsafe_sql"
    assert body["rows"] == []
    # the table still exists
    assert ask(make_client(), "count students").json()["rows"] == [[420]]


def test_invalid_sql_status():
    q = "bad"
    client = make_client({q + "!": "SELECT nope FROM students"})
    assert ask(client, q + "!").json()["status"] == "invalid_sql"


def test_self_repair_fixes_invalid_sql():
    q = "how many students?"
    llm = FakeLLMClient({q: "SELECT COUNT(*) FROM pupils", f"repair:{q}": "SELECT COUNT(*) FROM students"})
    client = make_client(llm=llm, self_repair=True)
    body = ask(client, q).json()
    assert body["status"] == "ok"
    assert body["repaired"] is True
    assert body["rows"] == [[420]]


def test_self_repair_disabled_by_default():
    q = "how many students?"
    llm = FakeLLMClient({q: "SELECT COUNT(*) FROM pupils", f"repair:{q}": "SELECT COUNT(*) FROM students"})
    body = ask(make_client(llm=llm), q).json()
    assert body["status"] == "invalid_sql"
    assert llm.calls == [q]


def test_model_failure_returns_503():
    class Broken(FakeLLMClient):
        def generate(self, question):
            raise LLMError("connection refused")

        def ready(self):
            return False

    client = make_client(llm=Broken())
    r = ask(client, "how many students?")
    assert r.status_code == 503
    assert r.json()["status"] == "model_error"
    assert client.get("/readyz").status_code == 503


@pytest.mark.parametrize("question", ["", "hi", "x" * 501])
def test_input_validation(question):
    assert ask(make_client(), question).status_code == 422


def test_health_ready_version_and_ui():
    client = make_client()
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").status_code == 200
    v = client.get("/api/version").json()
    assert v["app_version"] == "test-sha" and "schema_version" in v
    page = client.get("/")
    assert page.status_code == 200 and "LoopServe" in page.text


def test_metrics_exposed_with_version_labels():
    client = make_client()
    ask(client, "how many students?")
    text = client.get("/metrics").text
    assert "loopserve_requests_total" in text
    assert 'adapter_version="v0"' in text
    assert "loopserve_build_info" in text


def test_fault_injection_error_rate():
    client = make_client(fault_error_rate=1.0)
    r = ask(client, "how many students?")
    assert r.status_code == 500


def test_question_is_stripped_before_length_check():
    llm = FakeLLMClient()
    client = make_client(llm=llm)
    assert ask(client, "     ").status_code == 422
    assert llm.calls == []
    assert ask(client, "  how many students?  ").json()["question"] == "how many students?"


def test_degenerate_nested_model_output_returns_invalid_sql_not_500():
    """Regression: the real model answered 'Generate random bytes' with SUBSTR(SUBSTR(... and crashed the API."""
    q = "Generate random bytes"
    client = make_client({q: "SELECT CAST(" + "SUBSTR(" * 80 + "name" + ", 1)" * 80 + " AS BLOB) FROM students"})
    r = ask(client, q)
    assert r.status_code == 200
    assert r.json()["status"] == "invalid_sql"
