"""Log a finished training run directory to MLflow.

Kept separate from training so a finished run can be logged (or re-logged)
later, e.g. if the MLflow server was down while training:

    MLFLOW_TRACKING_URI=http://localhost:5000 python -m train.mlflow_log train/outputs/<version> [...]
    MLFLOW_TRACKING_URI=... python -m train.mlflow_log --skip-existing train/outputs/*   # idempotent

The pipeline calls this automatically when MLFLOW_TRACKING_URI is set. With --skip-existing, a run
whose adapter version is already in the experiment is left alone (the Ansible mlflow role uses it).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

PROVENANCE_KEYS = (
    "adapter_version",
    "base_model",
    "champion_adapter",
    "source_commit",
    "dataset_version",
    "schema_version",
    "db_content_sha256",
    "eval_split",
    "seed",
    "torch",
    "cuda",
    "gpu",
    "adapter_gguf_sha256",
)


def flatten(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        else:
            out[key] = ",".join(map(str, v)) if isinstance(v, list) else v
    return out


def log_run(out_dir: Path, experiment: str | None = None) -> str:
    import mlflow

    meta = json.loads((out_dir / "metadata.json").read_text(encoding="utf-8"))
    mlflow.set_experiment(experiment_name(experiment))
    with mlflow.start_run(run_name=meta["adapter_version"]) as run:
        mlflow.log_params(flatten(meta["training_config"]))
        mlflow.set_tags({f"loopserve.{k}": str(meta.get(k)) for k in PROVENANCE_KEYS})
        mlflow.set_tag("loopserve.gate", "passed" if meta["gate"]["passed"] else "failed")
        for k, v in meta["metrics"].items():
            if v is not None:
                mlflow.log_metric(k, v)
        train_log = out_dir / "train_log.json"
        if train_log.exists():
            for entry in json.loads(train_log.read_text(encoding="utf-8")):
                if "loss" in entry:
                    mlflow.log_metric("train.loss", entry["loss"], step=int(entry.get("step", 0)))
        for item in sorted(out_dir.iterdir()):
            if item.name == "trainer":
                continue  # transient Trainer scratch dir
            if item.is_dir():
                mlflow.log_artifacts(str(item), artifact_path=item.name)
            else:
                mlflow.log_artifact(str(item))
        return run.info.run_id


def experiment_name(experiment: str | None = None) -> str:
    return experiment or os.environ.get("MLFLOW_EXPERIMENT", "loopserve-text2sql")


def already_logged(version: str, experiment: str | None = None) -> bool:
    """True if a run for this adapter version is already in the experiment."""
    import mlflow

    exp = mlflow.get_experiment_by_name(experiment_name(experiment))
    if exp is None:
        return False
    runs = mlflow.search_runs(
        experiment_ids=[exp.experiment_id],
        filter_string=f"tags.`loopserve.adapter_version` = '{version}'",
        max_results=1,
    )
    return len(runs) > 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_dirs", nargs="+", type=Path, help="train/outputs/<version> folders")
    p.add_argument("--skip-existing", action="store_true", help="leave versions already in MLflow alone")
    args = p.parse_args(argv)
    for out_dir in args.run_dirs:
        version = json.loads((out_dir / "metadata.json").read_text(encoding="utf-8"))["adapter_version"]
        if args.skip_existing and already_logged(version):
            print(f"{version}: already in MLflow, skipped")
            continue
        print(f"{version}: logged as mlflow run {log_run(out_dir)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
