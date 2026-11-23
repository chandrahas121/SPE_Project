"""Log a finished training run directory to MLflow.

Kept separate from training so a finished run can be logged (or re-logged)
later, e.g. if the MLflow server was down while training:

    MLFLOW_TRACKING_URI=http://localhost:5000 python -m train.mlflow_log train/outputs/<version>

The pipeline calls this automatically when MLFLOW_TRACKING_URI is set.
"""

from __future__ import annotations

import json
import os
import sys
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
    mlflow.set_experiment(experiment or os.environ.get("MLFLOW_EXPERIMENT", "loopserve-text2sql"))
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


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print("mlflow run id:", log_run(Path(sys.argv[1])))
