"""LoRA supervised fine-tuning on verified (question, SQL) pairs.

Only the assistant's SQL tokens (and the end-of-turn token) contribute to the
loss; the system prompt and question are masked with -100.
"""

from __future__ import annotations

import math
from pathlib import Path

import torch
from peft import LoraConfig, get_peft_model
from transformers import AutoModelForCausalLM, DataCollatorForSeq2Seq, Trainer, TrainingArguments

from loopserve.prompts import build_messages
from train.common import _dtype_kwarg, device_and_dtype


class SFTDataset(torch.utils.data.Dataset):
    def __init__(self, rows: list[dict], tokenizer, max_len: int):
        self.items = []
        for r in rows:
            messages = build_messages(r["question"])
            prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            full = tokenizer.apply_chat_template(
                messages + [{"role": "assistant", "content": r["sql"]}], tokenize=False, add_generation_prompt=False
            )
            assert full.startswith(prompt), "chat template must extend the generation prompt"
            prompt_ids = tokenizer(prompt, add_special_tokens=False)["input_ids"]
            full_ids = tokenizer(full, add_special_tokens=False)["input_ids"][:max_len]
            labels = [-100] * len(prompt_ids) + full_ids[len(prompt_ids) :]
            self.items.append(
                {"input_ids": full_ids, "attention_mask": [1] * len(full_ids), "labels": labels[: len(full_ids)]}
            )

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, i: int) -> dict:
        return self.items[i]


def train_lora(rows: list[dict], tokenizer, cfg: dict, out_dir: Path, *, max_steps: int = -1) -> dict:
    """Train a fresh adapter on ``rows``; saves it to out_dir/adapter. Returns training summary."""
    device, dtype = device_and_dtype()
    model = AutoModelForCausalLM.from_pretrained(cfg["base_model"], **_dtype_kwarg(dtype))
    lc = cfg["lora"]
    model = get_peft_model(
        model,
        LoraConfig(
            r=lc["r"],
            lora_alpha=lc["alpha"],
            lora_dropout=lc["dropout"],
            target_modules=lc["target_modules"],
            task_type="CAUSAL_LM",
        ),
    )
    trainable, total = model.get_nb_trainable_parameters()

    tokenizer.padding_side = "right"
    t = cfg["training"]
    dataset = SFTDataset(rows, tokenizer, t["max_seq_len"])
    steps_per_epoch = math.ceil(len(dataset) / (t["batch_size"] * t["grad_accum"]))
    total_steps = max_steps if max_steps > 0 else steps_per_epoch * t["epochs"]

    args = TrainingArguments(
        output_dir=str(out_dir / "trainer"),
        num_train_epochs=t["epochs"],
        max_steps=max_steps,
        per_device_train_batch_size=t["batch_size"],
        gradient_accumulation_steps=t["grad_accum"],
        learning_rate=t["learning_rate"],
        lr_scheduler_type="cosine",
        warmup_steps=max(1, int(total_steps * t["warmup_fraction"])),
        logging_steps=5,
        save_strategy="no",
        report_to="none",
        seed=cfg["seed"],
        bf16=device == "cuda" and dtype == torch.bfloat16,
        fp16=device == "cuda" and dtype == torch.float16,
        dataloader_num_workers=0,
        remove_unused_columns=False,
    )
    collator = DataCollatorForSeq2Seq(tokenizer, padding=True, label_pad_token_id=-100, return_tensors="pt")
    trainer = Trainer(model=model, args=args, train_dataset=dataset, data_collator=collator)
    result = trainer.train()

    adapter_dir = out_dir / "adapter"
    model.save_pretrained(str(adapter_dir))
    return {
        "adapter_dir": str(adapter_dir),
        "train_examples": len(dataset),
        "trainable_params": trainable,
        "total_params": total,
        "steps": result.global_step,
        "final_train_loss": round(result.training_loss, 4),
        "log_history": trainer.state.log_history,
    }
