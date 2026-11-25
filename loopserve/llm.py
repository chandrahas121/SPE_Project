"""Model clients.

``LlamaServerClient`` talks to a llama.cpp ``llama-server`` sidecar through its
OpenAI-compatible API. The LoRA adapter is loaded by llama-server at start-up
(``--lora``), so one pod == one (base model, adapter) version.

``FakeLLMClient`` returns canned SQL. It is used by unit tests and by CI
integration tests so they don't need a 500 MB model.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol

import httpx

from loopserve.prompts import build_messages, build_repair_messages


class LLMError(Exception):
    pass


@dataclass
class Completion:
    text: str
    latency_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0


class LLMClient(Protocol):
    def generate(self, question: str) -> Completion: ...
    def repair(self, question: str, bad_sql: str, error: str) -> Completion: ...
    def ready(self) -> bool: ...


class LlamaServerClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 60.0,
        max_new_tokens: int = 200,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.max_new_tokens = max_new_tokens
        # ``transport`` lets tests swap in httpx.MockTransport; production uses the default.
        self._http = httpx.Client(timeout=timeout_s, transport=transport)

    def _chat(self, messages: list[dict[str, str]]) -> Completion:
        payload = {
            "messages": messages,
            "temperature": 0.0,  # deterministic serving and evaluation
            "max_tokens": self.max_new_tokens,
            "cache_prompt": True,
        }
        start = time.perf_counter()
        try:
            r = self._http.post(f"{self.base_url}/v1/chat/completions", json=payload)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise LLMError(f"model server error: {e}") from e
        latency_ms = (time.perf_counter() - start) * 1000
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"unexpected model server response: {str(data)[:200]}") from e
        usage = data.get("usage") or {}
        return Completion(
            text=text,
            latency_ms=latency_ms,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
        )

    def generate(self, question: str) -> Completion:
        return self._chat(build_messages(question))

    def repair(self, question: str, bad_sql: str, error: str) -> Completion:
        return self._chat(build_repair_messages(question, bad_sql, error))

    def ready(self) -> bool:
        try:
            return self._http.get(f"{self.base_url}/health", timeout=2.0).status_code == 200
        except httpx.HTTPError:
            return False


class FakeLLMClient:
    """Deterministic stand-in for tests. ``answers`` maps question -> SQL."""

    def __init__(self, answers: dict[str, str] | None = None, default: str = "SELECT COUNT(*) FROM students"):
        self.answers = answers or {}
        self.default = default
        self.calls: list[str] = []

    def generate(self, question: str) -> Completion:
        self.calls.append(question)
        return Completion(text=self.answers.get(question, self.default), latency_ms=1.0)

    def repair(self, question: str, bad_sql: str, error: str) -> Completion:
        self.calls.append(f"repair:{question}")
        return Completion(text=self.answers.get(f"repair:{question}", self.default), latency_ms=1.0)

    def ready(self) -> bool:
        return True


def make_client(backend: str, url: str, *, timeout_s: float, max_new_tokens: int) -> LLMClient:
    if backend == "fake":
        return FakeLLMClient()
    if backend == "llama":
        return LlamaServerClient(url, timeout_s=timeout_s, max_new_tokens=max_new_tokens)
    raise ValueError(f"unknown LLM_BACKEND '{backend}' (expected 'llama' or 'fake')")
