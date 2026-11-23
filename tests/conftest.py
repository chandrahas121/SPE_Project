from __future__ import annotations

import json
from pathlib import Path

import pytest

from loopserve.config import DEFAULT_DB_PATH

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
