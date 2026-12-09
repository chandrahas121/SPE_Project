"""Training-pipeline logic that needs no model, torch or GPU.

Model loading, generation and LoRA training run only in the training image
(GPU or ``--smoke`` on CPU). Everything that decides *what* the model is trained
on, how it is named and what gets logged is plain Python and is tested here.
"""

from __future__ import annotations

import json
import sys
import time
import types
from collections import Counter
from pathlib import Path

import pytest
import yaml

from train import sample_candidates as sc
from train.mlflow_log import PROVENANCE_KEYS, already_logged, flatten, log_run
from train.mlflow_log import main as mlflow_main
from train.versioning import adapter_version

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLD_SQL = "SELECT COUNT(*) FROM students"


def _cfg(**sft):
    return {"seed": 816, "sft": {"include_gold": True, "max_accepted_per_question": 2, **sft}}


# ---- verification (the reward) -------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT COUNT(student_id) FROM students", (True, "accepted")),  # different SQL, same result
        ("SELECT COUNT(*) FROM departments", (False, "wrong_result")),  # runs, but wrong answer
        ("SELECT nope FROM students", (False, "invalid_sql")),
        ("DELETE FROM students", (False, "unsafe_sql")),
    ],
)
def test_verify_rewards_results_not_execution(sql, expected, db_path):
    assert sc.verify(sql, [[420]], ordered=False, db_path=db_path) == expected


def test_verify_respects_order_when_gold_is_ordered(db_path):
    cheapest_two = "SELECT name FROM departments ORDER BY budget ASC LIMIT 2"  # History, English
    reversed_rows = [["English"], ["History"]]
    assert sc.verify(cheapest_two, reversed_rows, ordered=True, db_path=db_path)[1] == "wrong_result"
    assert sc.verify(cheapest_two, reversed_rows, ordered=False, db_path=db_path)[1] == "accepted"


# ---- SFT set construction ---------------------------------------------------------


def _ex(i, sql=GOLD_SQL):
    return {"id": f"train-{i}", "question": f"q{i}", "sql": sql}


def _cand(i, sql, verdict="accepted"):
    return {"id": f"train-{i}", "sql": sql, "verdict": verdict}


def test_sft_rows_gold_plus_distinct_verified_samples():
    candidates = [
        _cand(0, "select count(*) from students"),  # same as gold after normalisation -> skipped
        _cand(0, "SELECT COUNT(student_id) FROM students"),
        _cand(0, "SELECT COUNT(student_id) FROM students"),  # duplicate -> skipped
        _cand(0, "SELECT COUNT(name) FROM students"),
        _cand(0, "SELECT COUNT(1) FROM students"),  # over the per-question cap
        _cand(0, "SELECT 1", verdict="wrong_result"),  # rejected -> never used
    ]
    rows = sc.build_sft_rows([_ex(0)], candidates, _cfg())
    assert [(r["sql"], r["source"]) for r in rows] == [
        (GOLD_SQL, "gold"),
        ("SELECT COUNT(student_id) FROM students", "accepted_sample"),
        ("SELECT COUNT(name) FROM students", "accepted_sample"),
    ]
    assert all(r["question"] == "q0" for r in rows)


def test_sft_rows_without_gold_and_unsolved_questions():
    rows = sc.build_sft_rows([_ex(0), _ex(1)], [_cand(1, "SELECT COUNT(1) FROM students")], _cfg(include_gold=False))
    assert rows == [{"question": "q1", "sql": "SELECT COUNT(1) FROM students", "source": "accepted_sample"}]


def test_sft_rows_apply_degrade_fraction():
    examples = [_ex(i, f"SELECT {i}") for i in range(10)]
    rows = sc.build_sft_rows(examples, [], _cfg(corrupt_fraction=0.5))
    assert sum(r["source"] == "corrupted" for r in rows) <= 5
    assert any(r["source"] == "corrupted" for r in rows)


# ---- label corruption (rollback-demo adapter) ----------------------------------------


def _rows(n):
    return [{"question": f"q{i}", "sql": f"SELECT {i}", "source": "gold"} for i in range(n)]


def test_zero_fraction_is_identity():
    rows = _rows(5)
    assert sc.corrupt_labels(rows, 0.0, seed=1) == _rows(5)


def test_corruption_shuffles_labels_but_keeps_questions():
    rows = sc.corrupt_labels(_rows(20), 0.6, seed=816)
    assert [r["question"] for r in rows] == [f"q{i}" for i in range(20)]
    assert Counter(r["sql"] for r in rows) == Counter(f"SELECT {i}" for i in range(20))  # a permutation
    touched = [r for r in rows if r["source"] == "corrupted"]
    assert len(touched) == 12
    assert sum(r["sql"] != f"SELECT {r['question'][1:]}" for r in rows) >= 6  # most labels really moved


def test_corruption_is_deterministic_per_seed():
    assert sc.corrupt_labels(_rows(30), 0.5, seed=7) == sc.corrupt_labels(_rows(30), 0.5, seed=7)
    assert sc.corrupt_labels(_rows(30), 0.5, seed=7) != sc.corrupt_labels(_rows(30), 0.5, seed=8)


# ---- rejection sampling loop (generation stubbed) ---------------------------------------


def test_rejection_sample_with_stubbed_model(monkeypatch, splits):
    examples = splits["train"][:3]
    gold = {e["question"]: e["sql"] for e in examples}
    calls = []

    def fake_generate(model, tokenizer, prompts, *, n, greedy, temperature, top_p, max_new_tokens):
        calls.append({"n": n, "greedy": greedy, "batch": len(prompts)})
        # candidate 0: gold in a fence (accepted); candidate 1: broken SQL (invalid)
        return [[f"```sql\n{gold[p]}\n```", "SELECT nope FROM students"] for p in prompts]

    fake_common = types.ModuleType("train.common")
    fake_common.chat_prompt = lambda tok, q: q
    fake_common.generate = fake_generate
    monkeypatch.setitem(sys.modules, "train.common", fake_common)

    cfg = {"sampling": {"k": 2, "temperature": 0.8, "top_p": 0.95, "max_new_tokens": 64, "batch_questions": 2}}
    logs = []
    candidates, stats = sc.rejection_sample(None, None, examples, cfg, log=logs.append)

    assert calls == [{"n": 2, "greedy": False, "batch": 2}, {"n": 2, "greedy": False, "batch": 1}]
    assert len(candidates) == 6
    assert stats["questions"] == 3
    assert stats["acceptance_rate"] == 0.5
    assert stats["solve_rate_pass_at_k"] == 1.0
    assert stats["verdicts"] == {"accepted": 3, "invalid_sql": 3}
    assert len(logs) == 2 and logs[-1].startswith("sampled 3/3")


# ---- version naming ---------------------------------------------------------------------


def test_adapter_version_is_utc_and_suffixed():
    t = 1_795_000_000  # 2026-11-18 11:06:40 UTC = 16:36 IST
    assert adapter_version(now=t) == "a20261118-1106"
    assert adapter_version(smoke=True, now=t) == "a20261118-1106-smoke"
    assert adapter_version(degrade=0.6, now=t) == "a20261118-1106-degraded"
    assert adapter_version(smoke=True, degrade=0.6, now=t) == "a20261118-1106-smoke-degraded"


def test_adapter_version_ignores_local_timezone(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        assert adapter_version(now=0) == "a19700101-0000"
    finally:
        monkeypatch.undo()
        time.tzset()


# ---- MLflow logging ---------------------------------------------------------------------


def test_flatten_nested_config():
    cfg = {"lora": {"r": 16, "target_modules": ["q_proj", "v_proj"]}, "seed": 816, "a": {"b": {"c": 1}}}
    assert flatten(cfg) == {"lora.r": 16, "lora.target_modules": "q_proj,v_proj", "seed": 816, "a.b.c": 1}


class FakeMlflow(types.ModuleType):
    def __init__(self):
        super().__init__("mlflow")
        self.params, self.tags, self.metrics, self.artifacts = {}, {}, [], []
        self.experiment = None

    def set_experiment(self, name):
        self.experiment = name

    def start_run(self, run_name):
        self.run_name = run_name
        run = types.SimpleNamespace(info=types.SimpleNamespace(run_id="run-123"))

        class Ctx:
            def __enter__(self_inner):
                return run

            def __exit__(self_inner, *exc):
                return False

        return Ctx()

    def log_params(self, p):
        self.params.update(p)

    def set_tags(self, t):
        self.tags.update(t)

    def set_tag(self, k, v):
        self.tags[k] = v

    def log_metric(self, k, v, step=None):
        self.metrics.append((k, v, step))

    def log_artifact(self, path):
        self.artifacts.append(Path(path).name)

    def log_artifacts(self, path, artifact_path):
        self.artifacts.append(artifact_path + "/")

    # lookups used by --skip-existing: logged versions live in self.logged
    logged: set = set()
    has_experiment = True

    def get_experiment_by_name(self, name):
        return types.SimpleNamespace(experiment_id="1") if self.has_experiment else None

    def search_runs(self, experiment_ids, filter_string, max_results):
        version = filter_string.split("= '")[1].rstrip("'")
        return ["run"] if version in self.logged else []


def test_log_run_records_params_tags_metrics_and_artifacts(tmp_path, monkeypatch):
    meta = {
        "adapter_version": "a20261125-0400",
        "training_config": {"lora": {"r": 16}, "seed": 816},
        "gate": {"passed": False},
        "metrics": {"candidate.execution_accuracy": 0.7, "candidate.accuracy_unseen_templates": None},
        **{k: f"v-{k}" for k in PROVENANCE_KEYS if k != "adapter_version"},
    }
    (tmp_path / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    (tmp_path / "train_log.json").write_text(
        json.dumps([{"loss": 1.5, "step": 10}, {"eval": 1}, {"loss": 0.9, "step": 20}]), encoding="utf-8"
    )
    (tmp_path / "adapter").mkdir()
    (tmp_path / "trainer").mkdir()  # transient checkpoints: must not be uploaded

    fake = FakeMlflow()
    monkeypatch.setitem(sys.modules, "mlflow", fake)
    monkeypatch.delenv("MLFLOW_EXPERIMENT", raising=False)

    assert log_run(tmp_path) == "run-123"
    assert fake.experiment == "loopserve-text2sql"
    assert fake.run_name == "a20261125-0400"
    assert fake.params == {"lora.r": 16, "seed": 816}
    assert fake.tags["loopserve.gate"] == "failed"
    assert fake.tags["loopserve.adapter_version"] == "a20261125-0400"
    assert set(PROVENANCE_KEYS) <= {k.removeprefix("loopserve.") for k in fake.tags}
    assert ("candidate.execution_accuracy", 0.7, None) in fake.metrics
    assert not any(k == "candidate.accuracy_unseen_templates" for k, *_ in fake.metrics)  # None skipped
    assert [(v, s) for k, v, s in fake.metrics if k == "train.loss"] == [(1.5, 10), (0.9, 20)]
    assert sorted(fake.artifacts) == ["adapter/", "metadata.json", "train_log.json"]


def test_log_run_honours_experiment_override(tmp_path, monkeypatch):
    meta = {"adapter_version": "x", "training_config": {}, "gate": {"passed": True}, "metrics": {}}
    (tmp_path / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    fake = FakeMlflow()
    monkeypatch.setitem(sys.modules, "mlflow", fake)
    log_run(tmp_path, experiment="ablation")
    assert fake.experiment == "ablation" and fake.tags["loopserve.gate"] == "passed"


def _run_dir(root: Path, version: str) -> Path:
    d = root / version
    d.mkdir()
    meta = {"adapter_version": version, "training_config": {}, "gate": {"passed": True}, "metrics": {}}
    (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    return d


def test_cli_skip_existing_logs_only_new_versions(tmp_path, monkeypatch, capsys):
    fake = FakeMlflow()
    fake.logged = {"a1"}
    monkeypatch.setitem(sys.modules, "mlflow", fake)
    runs = [_run_dir(tmp_path, "a1"), _run_dir(tmp_path, "a2")]
    assert mlflow_main(["--skip-existing", *map(str, runs)]) == 0
    out = capsys.readouterr().out
    assert "a1: already in MLflow, skipped" in out and "a2: logged as mlflow run run-123" in out
    assert fake.run_name == "a2"


def test_cli_without_skip_logs_every_run(tmp_path, monkeypatch, capsys):
    fake = FakeMlflow()
    fake.logged = {"a1"}
    monkeypatch.setitem(sys.modules, "mlflow", fake)
    assert mlflow_main([str(_run_dir(tmp_path, "a1"))]) == 0
    assert "a1: logged" in capsys.readouterr().out


def test_nothing_is_logged_yet_when_the_experiment_is_new(monkeypatch):
    fake = FakeMlflow()
    fake.has_experiment = False
    monkeypatch.setitem(sys.modules, "mlflow", fake)
    assert already_logged("a1") is False


# ---- committed training config ------------------------------------------------------------


def test_committed_config_is_safe_to_release():
    cfg = yaml.safe_load((REPO_ROOT / "train" / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["sft"]["corrupt_fraction"] == 0.0, "degraded labels must only come from --degrade"
    assert cfg["training"]["batch_size"] * cfg["training"]["grad_accum"] == 16
    assert cfg["training"]["batch_size"] <= 2, "batch 4 ran out of memory on the 8 GB laptop GPU"
    gate = cfg["gate"]
    assert gate["eval_split"] == "test"
    # the base model (accuracy 0.629, invalid 0.157) must not pass the absolute bar by default on invalid rate,
    # and the accuracy floor must sit below the baseline so a neutral adapter isn't rejected for noise
    assert 0.5 <= gate["min_accuracy"] < 0.629
    assert gate["max_invalid_rate"] < 0.157
    assert 0 < gate["max_accuracy_drop"] <= 0.02
