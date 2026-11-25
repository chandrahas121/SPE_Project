"""Rejection sampling: generate k SQL candidates per training question and keep
only those whose execution result matches the gold answer.

Note on terminology: this is rejection-sampling fine-tuning / expert iteration
with a verifiable reward. It is not PPO/GRPO/RL. Verification is by RESULT
comparison against a trusted gold query, not just "it executed", because a
query can run successfully and still answer the wrong question.

Rejected candidates are kept in candidates.jsonl: paired with accepted ones
for the same question they form preference pairs for a possible later DPO step.
"""

from __future__ import annotations

import random
import time
from collections import defaultdict

from loopserve.config import DEFAULT_DB_PATH
from loopserve.evaluation import run_sql_locally
from loopserve.executor import execute_readonly
from loopserve.prompts import extract_sql
from loopserve.scoring import has_top_level_order_by, normalize_sql, results_match


def verify(sql: str, gold_rows: list, ordered: bool, db_path=DEFAULT_DB_PATH) -> tuple[bool, str]:
    status, rows, _err = run_sql_locally(sql, db_path)
    if status != "ok":
        return False, status
    return (True, "accepted") if results_match(rows, gold_rows, ordered=ordered) else (False, "wrong_result")


def rejection_sample(model, tokenizer, examples: list[dict], cfg: dict, *, log=print) -> tuple[list[dict], dict]:
    """Returns (all candidates with verdicts, stats)."""
    # Imported here so verify/build_sft_rows/corrupt_labels stay usable (and testable) without torch.
    from train.common import chat_prompt, generate

    s = cfg["sampling"]
    candidates: list[dict] = []
    t0 = time.time()
    for start in range(0, len(examples), s["batch_questions"]):
        batch = examples[start : start + s["batch_questions"]]
        prompts = [chat_prompt(tokenizer, ex["question"]) for ex in batch]
        outs = generate(
            model,
            tokenizer,
            prompts,
            n=s["k"],
            greedy=False,
            temperature=s["temperature"],
            top_p=s["top_p"],
            max_new_tokens=s["max_new_tokens"],
        )
        for ex, completions in zip(batch, outs, strict=True):
            gold_rows = execute_readonly(ex["sql"], DEFAULT_DB_PATH).rows
            ordered = has_top_level_order_by(ex["sql"])
            for text in completions:
                sql = extract_sql(text)
                ok, verdict = verify(sql, gold_rows, ordered)
                candidates.append(
                    {"id": ex["id"], "question": ex["question"], "gold_sql": ex["sql"], "sql": sql, "verdict": verdict}
                )
        log(f"sampled {min(start + len(batch), len(examples))}/{len(examples)} questions ({time.time() - t0:.0f}s)")

    per_q = defaultdict(list)
    verdicts = defaultdict(int)
    for c in candidates:
        per_q[c["id"]].append(c["verdict"] == "accepted")
        verdicts[c["verdict"]] += 1
    n_cand = len(candidates) or 1
    stats = {
        "questions": len(per_q),
        "candidates": len(candidates),
        "acceptance_rate": round(verdicts["accepted"] / n_cand, 4),
        "solve_rate_pass_at_k": round(sum(any(v) for v in per_q.values()) / max(len(per_q), 1), 4),
        "verdicts": dict(verdicts),
        "seconds": round(time.time() - t0, 1),
    }
    return candidates, stats


def build_sft_rows(examples: list[dict], candidates: list[dict], cfg: dict) -> list[dict]:
    """Fine-tuning rows: gold query + up to N distinct verified model samples per question."""
    accepted = defaultdict(list)
    for c in candidates:
        if c["verdict"] == "accepted":
            accepted[c["id"]].append(c["sql"])
    rows = []
    for ex in examples:
        seen: set[str] = set()
        if cfg["sft"]["include_gold"]:
            rows.append({"question": ex["question"], "sql": ex["sql"], "source": "gold"})
            seen.add(normalize_sql(ex["sql"]))
        taken = 0
        for sql in accepted[ex["id"]]:
            key = normalize_sql(sql)
            if key in seen or taken >= cfg["sft"]["max_accepted_per_question"]:
                continue
            seen.add(key)
            taken += 1
            rows.append({"question": ex["question"], "sql": sql, "source": "accepted_sample"})
    return corrupt_labels(rows, cfg["sft"].get("corrupt_fraction", 0.0), cfg["seed"])


def corrupt_labels(rows: list[dict], fraction: float, seed: int) -> list[dict]:
    """DEMO ONLY: pair a fraction of questions with another question's SQL.

    Produces a deliberately degraded adapter for the canary-rollback
    demonstration. Never used for a real release (fraction defaults to 0).
    """
    if fraction <= 0:
        return rows
    rng = random.Random(seed)
    idx = rng.sample(range(len(rows)), int(len(rows) * fraction))
    shuffled = [rows[i]["sql"] for i in idx]
    rng.shuffle(shuffled)
    for i, sql in zip(idx, shuffled, strict=True):
        rows[i] = {**rows[i], "sql": sql, "source": "corrupted"}
    return rows
