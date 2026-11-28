"""End-to-end model-improvement run.

    python -m train.pipeline --config train/config.yaml
    python -m train.pipeline --config train/config.yaml --champion-adapter path/to/current/adapter
    python -m train.pipeline --smoke          # tiny CPU run that exercises every step
    python -m train.pipeline --degrade 0.6    # DEMO: deliberately bad adapter for the rollback demo

Steps
  1. provenance  : git SHA, dataset/schema/DB hashes, config, seed
  2. sampling    : rejection-sample k candidates per train question from the champion
  3. sft data    : gold + verified samples
  4. training    : fresh LoRA adapter on the base model
  5. evaluation  : champion and candidate on the held-out test split (same code, same GPU)
  6. gate        : candidate must clear absolute + relative thresholds
  7. release     : metadata.json (+ adapter.gguf if LLAMA_CPP_DIR is set)
  8. tracking    : everything logged to MLflow when MLFLOW_TRACKING_URI is set

Exit code: 0 = gate passed, 2 = gate failed (artifacts are still written).
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import subprocess
import sys
import time
from pathlib import Path

# Must be set before torch allocates anything: reduces fragmentation on the 8 GB laptop GPU.
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

import torch  # noqa: E402

from loopserve.config import DEFAULT_DB_PATH
from loopserve.evaluation import check_thresholds, evaluate, load_split, predictor_from_completion_fn, summary
from loopserve.schema import schema_version
from train.common import (
    REPO_ROOT,
    chat_prompt,
    generate,
    git_sha,
    load_config,
    load_model,
    load_tokenizer,
    set_seed,
    sha256_file,
    write_json,
    write_jsonl,
)
from train.sample_candidates import build_sft_rows, rejection_sample
from train.train_lora import train_lora
from train.versioning import adapter_version

MANIFEST = json.loads((REPO_ROOT / "data" / "manifest.json").read_text(encoding="utf-8"))


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def hf_predictor(model, tokenizer, max_new_tokens: int):
    def complete(question: str) -> tuple[str, float]:
        t0 = time.perf_counter()
        text = generate(model, tokenizer, [chat_prompt(tokenizer, question)], max_new_tokens=max_new_tokens)[0][0]
        return text, (time.perf_counter() - t0) * 1000

    return predictor_from_completion_fn(complete, DEFAULT_DB_PATH)


def evaluate_model(base_model: str, adapter, tokenizer, examples: list[dict], max_new_tokens: int) -> dict:
    model = load_model(base_model, adapter)
    report = evaluate(examples, hf_predictor(model, tokenizer, max_new_tokens), DEFAULT_DB_PATH)
    del model
    _free()
    return report


def _free() -> None:
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def export_gguf(adapter_dir: Path, base_model: str, out_file: Path) -> str | None:
    """Convert the PEFT adapter to llama.cpp's GGUF LoRA format (needs a llama.cpp checkout)."""
    llama_dir = os.environ.get("LLAMA_CPP_DIR")
    if not llama_dir:
        log("LLAMA_CPP_DIR not set: skipping GGUF export")
        return None
    from huggingface_hub import snapshot_download

    base_dir = snapshot_download(base_model, allow_patterns=["*.json", "*.model", "*.txt"])
    cmd = [
        sys.executable,
        str(Path(llama_dir) / "convert_lora_to_gguf.py"),
        "--base",
        base_dir,
        "--outfile",
        str(out_file),
        "--outtype",
        "f16",
        str(adapter_dir),
    ]
    log("exporting GGUF: " + " ".join(cmd))
    subprocess.run(cmd, check=True)
    return sha256_file(out_file)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=str(REPO_ROOT / "train" / "config.yaml"))
    p.add_argument("--champion-adapter", default=None, help="adapter currently in production (default: base model)")
    p.add_argument("--out", default=None, help="output dir (default: train/outputs/<version>)")
    p.add_argument("--smoke", action="store_true", help="tiny run to test the plumbing (CPU friendly)")
    p.add_argument(
        "--degrade",
        type=float,
        default=0.0,
        help="DEMO ONLY: fraction of training labels to shuffle, to build a bad adapter for the rollback demo",
    )
    args = p.parse_args(argv)

    cfg = load_config(args.config)
    max_steps = -1
    train_examples = load_split("train")
    eval_examples = load_split(cfg["gate"]["eval_split"])
    if args.smoke:
        cfg["sampling"].update(k=2, batch_questions=2, max_new_tokens=64)
        cfg["training"].update(epochs=1, batch_size=2)
        max_steps = 2
        train_examples, eval_examples = train_examples[:3], eval_examples[:3]

    if args.degrade:
        cfg["sft"]["corrupt_fraction"] = args.degrade
    set_seed(cfg["seed"])
    version = adapter_version(smoke=args.smoke, degrade=args.degrade)
    out_dir = Path(args.out or REPO_ROOT / "train" / "outputs" / version)
    out_dir.mkdir(parents=True, exist_ok=True)
    provenance = {
        "adapter_version": version,
        "base_model": cfg["base_model"],
        "champion_adapter": args.champion_adapter or "base",
        "source_commit": git_sha(),
        "dataset_version": MANIFEST["dataset_version"],
        "dataset_sha256": {k: v["sha256"] for k, v in MANIFEST["splits"].items()},
        "schema_version": schema_version(),
        "db_content_sha256": MANIFEST["db_content_sha256"],
        "eval_split": cfg["gate"]["eval_split"],
        "seed": cfg["seed"],
        "torch": torch.__version__,
        "cuda": torch.version.cuda,
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "smoke": args.smoke,
    }
    log(f"run {version} -> {out_dir}  ({provenance['gpu']})")

    tokenizer = load_tokenizer(cfg["base_model"])

    # 2. rejection sampling from the champion
    log(f"rejection sampling: {len(train_examples)} questions x k={cfg['sampling']['k']}")
    sampler = load_model(cfg["base_model"], args.champion_adapter)
    candidates, sample_stats = rejection_sample(sampler, tokenizer, train_examples, cfg, log=log)
    del sampler
    _free()
    write_jsonl(out_dir / "candidates.jsonl", candidates)
    write_json(out_dir / "sampling_stats.json", sample_stats)
    log(f"sampling: {sample_stats}")

    # 3. fine-tuning set
    sft_rows = build_sft_rows(train_examples, candidates, cfg)
    write_jsonl(out_dir / "sft.jsonl", sft_rows)
    log(f"sft rows: {len(sft_rows)} ({sum(r['source'] == 'accepted_sample' for r in sft_rows)} from samples)")

    # 4. training
    log("training LoRA adapter")
    train_summary = train_lora(sft_rows, tokenizer, cfg, out_dir, max_steps=max_steps)
    write_json(out_dir / "train_log.json", train_summary["log_history"])
    log(f"training done: loss={train_summary['final_train_loss']} steps={train_summary['steps']}")

    # 5. evaluation: champion vs candidate, identical conditions
    mnt = cfg["sampling"]["max_new_tokens"]
    log(f"evaluating champion ({provenance['champion_adapter']}) on {len(eval_examples)} examples")
    champion = evaluate_model(cfg["base_model"], args.champion_adapter, tokenizer, eval_examples, mnt)
    log("evaluating candidate")
    candidate = evaluate_model(cfg["base_model"], train_summary["adapter_dir"], tokenizer, eval_examples, mnt)
    write_json(out_dir / "eval_champion.json", champion)
    write_json(out_dir / "eval_candidate.json", candidate)
    print("--- champion ---\n" + summary(champion) + "\n--- candidate ---\n" + summary(candidate))

    # 6. gate
    g = cfg["gate"]
    failures = check_thresholds(
        candidate,
        min_accuracy=g["min_accuracy"],
        max_invalid_rate=g["max_invalid_rate"],
        baseline=champion,
        max_accuracy_drop=g["max_accuracy_drop"],
    )
    gate = {"passed": not failures, "failures": failures, "thresholds": g}
    write_json(out_dir / "gate.json", gate)
    log("GATE PASSED" if gate["passed"] else f"GATE FAILED: {failures}")

    # 7. release artifacts
    gguf_sha = export_gguf(Path(train_summary["adapter_dir"]), cfg["base_model"], out_dir / "adapter.gguf")
    metrics = {
        "candidate.execution_accuracy": candidate["execution_accuracy"],
        "candidate.accuracy_unseen_templates": candidate["accuracy_unseen_templates"],
        "candidate.invalid_sql_rate": candidate["invalid_sql_rate"],
        "candidate.exact_match": candidate["exact_match"],
        "champion.execution_accuracy": champion["execution_accuracy"],
        "champion.invalid_sql_rate": champion["invalid_sql_rate"],
        "sampling.acceptance_rate": sample_stats["acceptance_rate"],
        "sampling.solve_rate_pass_at_k": sample_stats["solve_rate_pass_at_k"],
        "train.final_loss": train_summary["final_train_loss"],
        "train.examples": train_summary["train_examples"],
    }
    metadata = {
        **provenance,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "training_config": cfg,
        "trainable_params": train_summary["trainable_params"],
        "metrics": metrics,
        "gate": gate,
        "artifacts": {"adapter_dir": "adapter/", "adapter_gguf": "adapter.gguf" if gguf_sha else None},
        "adapter_gguf_sha256": gguf_sha,
    }
    write_json(out_dir / "metadata.json", metadata)

    # 8. tracking (same code path as `python -m train.mlflow_log <out_dir>`)
    if os.environ.get("MLFLOW_TRACKING_URI"):
        from train.mlflow_log import log_run

        log(f"logged to MLflow: run {log_run(out_dir)}")

    log(f"done: {out_dir}")
    return 0 if gate["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
