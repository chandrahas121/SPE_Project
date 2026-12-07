"""Runtime configuration, read from environment variables.

Everything that differs between environments (local, CI, Kubernetes stable,
Kubernetes canary) is an env var so the same image runs everywhere.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = REPO_ROOT / "data" / "university.db"


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # Data
    db_path: Path = field(default_factory=lambda: Path(_env("DB_PATH", str(DEFAULT_DB_PATH))))
    max_rows: int = field(default_factory=lambda: _env_int("MAX_ROWS", 200))
    sql_timeout_ms: int = field(default_factory=lambda: _env_int("SQL_TIMEOUT_MS", 2000))

    # Model server
    llm_backend: str = field(default_factory=lambda: _env("LLM_BACKEND", "llama"))  # llama | fake
    llm_url: str = field(default_factory=lambda: _env("LLM_URL", "http://localhost:8080"))
    llm_timeout_s: float = field(default_factory=lambda: _env_float("LLM_TIMEOUT_S", 60.0))
    max_new_tokens: int = field(default_factory=lambda: _env_int("MAX_NEW_TOKENS", 200))
    self_repair: bool = field(default_factory=lambda: _env_bool("SELF_REPAIR", False))
    # Send one question to the model before reporting ready, so the first real request (and a
    # canary's latency SLO) doesn't pay llama-server's cold prompt processing.
    warmup: bool = field(default_factory=lambda: _env_bool("WARMUP", True))
    # llama-server's parallel slots (its -np flag); each has its own prompt cache to warm.
    llm_slots: int = field(default_factory=lambda: _env_int("LLM_SLOTS", 2))

    # Version identity (injected by Helm / Jenkins / downward API)
    app_version: str = field(default_factory=lambda: _env("APP_VERSION", "dev"))
    model_name: str = field(default_factory=lambda: _env("MODEL_NAME", "qwen2.5-coder-0.5b-instruct"))
    adapter_version: str = field(default_factory=lambda: _env("ADAPTER_VERSION", "base"))
    revision: str = field(default_factory=lambda: _env("REVISION", "local"))
    pod_name: str = field(default_factory=lambda: _env("POD_NAME", os.environ.get("HOSTNAME", "local")))

    # Logging
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
    log_questions: bool = field(default_factory=lambda: _env_bool("LOG_QUESTIONS", True))

    # Fault injection: ONLY for the controlled rollback demo. Defaults are off.
    fault_latency_ms: int = field(default_factory=lambda: _env_int("FAULT_LATENCY_MS", 0))
    fault_error_rate: float = field(default_factory=lambda: _env_float("FAULT_ERROR_RATE", 0.0))

    def served_by(self) -> dict[str, str]:
        return {
            "app_version": self.app_version,
            "model_name": self.model_name,
            "adapter_version": self.adapter_version,
            "revision": self.revision,
            "pod": self.pod_name,
        }


def get_settings() -> Settings:
    return Settings()
