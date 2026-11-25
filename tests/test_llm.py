"""llama.cpp client: request shape and every failure mode, with no real server (httpx.MockTransport)."""

from __future__ import annotations

import json

import httpx
import pytest

from loopserve.llm import FakeLLMClient, LlamaServerClient, LLMError, make_client
from loopserve.prompts import system_prompt


def chat_response(content="SELECT 1", usage=None, status=200) -> httpx.Response:
    body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(status, json=body)


def client_with(handler, **kwargs) -> LlamaServerClient:
    return LlamaServerClient("http://llm:8080/", transport=httpx.MockTransport(handler), **kwargs)


def test_generate_sends_deterministic_chat_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["payload"] = json.loads(request.content)
        return chat_response("SELECT COUNT(*) FROM students", usage={"prompt_tokens": 120, "completion_tokens": 9})

    c = client_with(handler, max_new_tokens=77).generate("  How many students?  ")
    assert seen["url"] == "http://llm:8080/v1/chat/completions"  # trailing slash stripped
    payload = seen["payload"]
    assert payload["temperature"] == 0.0
    assert payload["max_tokens"] == 77
    assert payload["cache_prompt"] is True
    assert payload["messages"][0] == {"role": "system", "content": system_prompt()}
    assert payload["messages"][1] == {"role": "user", "content": "How many students?"}
    assert c.text == "SELECT COUNT(*) FROM students"
    assert (c.prompt_tokens, c.completion_tokens) == (120, 9)
    assert c.latency_ms >= 0


def test_missing_usage_defaults_to_zero_tokens():
    c = client_with(lambda r: chat_response(usage=None)).generate("q")
    assert (c.prompt_tokens, c.completion_tokens) == (0, 0)


def test_repair_sends_failed_query_and_error():
    seen = {}

    def handler(request):
        seen["messages"] = json.loads(request.content)["messages"]
        return chat_response("SELECT COUNT(*) FROM students")

    client_with(handler).repair("how many?", "SELECT COUNT(*) FROM pupils", "no such table: pupils")
    roles = [m["role"] for m in seen["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert seen["messages"][2]["content"] == "SELECT COUNT(*) FROM pupils"
    assert "no such table: pupils" in seen["messages"][3]["content"]


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(lambda r: httpx.Response(500, text="boom"), id="http-500"),
        pytest.param(lambda r: httpx.Response(503, json={"error": "loading model"}), id="http-503"),
        pytest.param(lambda r: httpx.Response(200, text="not json"), id="non-json"),
    ],
)
def test_server_errors_raise_llm_error(handler):
    with pytest.raises(LLMError, match="model server error"):
        client_with(handler).generate("q")


@pytest.mark.parametrize(
    "exc",
    [httpx.ReadTimeout("timed out"), httpx.ConnectError("connection refused"), httpx.RemoteProtocolError("eof")],
    ids=["timeout", "refused", "protocol"],
)
def test_transport_failures_raise_llm_error(exc):
    def handler(request):
        raise exc

    with pytest.raises(LLMError, match="model server error"):
        client_with(handler).generate("q")


@pytest.mark.parametrize(
    "body",
    [{}, {"choices": []}, {"choices": [{}]}, {"choices": [{"message": None}]}, ["not", "a", "dict"]],
    ids=["empty", "no-choices", "no-message", "null-message", "list"],
)
def test_unexpected_response_shape_raises_llm_error(body):
    with pytest.raises(LLMError, match="unexpected model server response"):
        client_with(lambda r: httpx.Response(200, json=body)).generate("q")


def test_ready_reflects_health_endpoint():
    def healthy(request):
        assert request.url.path == "/health"
        return httpx.Response(200, json={"status": "ok"})

    assert client_with(healthy).ready() is True
    assert client_with(lambda r: httpx.Response(503)).ready() is False


def test_ready_is_false_when_server_unreachable():
    def handler(request):
        raise httpx.ConnectError("refused")

    assert client_with(handler).ready() is False


def test_fake_client_records_calls_and_uses_defaults():
    fake = FakeLLMClient({"q": "SELECT 1"}, default="SELECT 2")
    assert fake.generate("q").text == "SELECT 1"
    assert fake.generate("other").text == "SELECT 2"
    assert fake.repair("q", "bad", "err").text == "SELECT 2"
    assert fake.calls == ["q", "other", "repair:q"]
    assert fake.ready()


def test_make_client_backends():
    assert isinstance(make_client("fake", "", timeout_s=1, max_new_tokens=1), FakeLLMClient)
    llama = make_client("llama", "http://x:1/", timeout_s=1, max_new_tokens=5)
    assert isinstance(llama, LlamaServerClient)
    assert llama.base_url == "http://x:1" and llama.max_new_tokens == 5
    with pytest.raises(ValueError, match="unknown LLM_BACKEND"):
        make_client("openai", "", timeout_s=1, max_new_tokens=1)
