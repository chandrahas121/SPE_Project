from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from hypothesis import settings

from loopserve.config import DEFAULT_DB_PATH

# Bounded, reproducible fuzzing on every commit; HYPOTHESIS_PROFILE=thorough for a long local run.
settings.register_profile("ci", max_examples=150, derandomize=True, print_blob=True)
settings.register_profile("thorough", max_examples=3000)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))

DATA_DIR = DEFAULT_DB_PATH.parent


@pytest.fixture(scope="session")
def db_path() -> Path:
    assert DEFAULT_DB_PATH.exists(), "run `python -m scripts.build_db` first"
    return DEFAULT_DB_PATH


def load_split(name: str) -> list[dict]:
    with (DATA_DIR / "splits" / f"{name}.jsonl").open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


@pytest.fixture(scope="session")
def splits() -> dict[str, list[dict]]:
    return {name: load_split(name) for name in ("train", "dev", "test", "golden")}
