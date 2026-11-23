"""Prompt construction and SQL extraction.

Training (train/) and serving (loopserve/api.py) both build prompts here, so a
fine-tuned adapter always sees exactly the format it was trained on. The schema
goes in the system message: it is identical for every request, which lets
llama-server reuse its KV cache for that prefix (a large CPU latency win).
"""

from __future__ import annotations

import re

from loopserve.schema import prompt_schema

SYSTEM_TEMPLATE = """You translate questions into SQLite queries for this database:

{schema}
Rules:
- Answer with exactly one SQLite SELECT query and nothing else.
- Use only the tables and columns above.
- Use JOINs on the *_id columns to connect tables."""


def system_prompt() -> str:
    return SYSTEM_TEMPLATE.format(schema=prompt_schema())


def build_messages(question: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": question.strip()},
    ]


def build_repair_messages(question: str, bad_sql: str, error: str) -> list[dict[str, str]]:
    """One-shot self-repair: show the model its failed query and the error."""
    return build_messages(question) + [
        {"role": "assistant", "content": bad_sql},
        {"role": "user", "content": f"That query failed: {error}\nWrite a corrected SQLite SELECT query."},
    ]


_FENCE_RE = re.compile(r"```(?:sql|sqlite)?\s*(.*?)```", re.S | re.I)
_SELECT_START_RE = re.compile(r"\b(WITH|SELECT)\b", re.I)


def extract_sql(text: str) -> str:
    """Pull the SQL out of a model completion.

    Handles ```sql fences, leading chatter ("Here is the query: ...") and
    trailing explanations. Returns only the first statement, without ';'.
    """
    text = (text or "").strip()
    m = _FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    else:
        start = _SELECT_START_RE.search(text)
        if start:
            text = text[start.start() :]
    # Cut at the first statement terminator that is not inside a string literal.
    out, quote = [], None
    for ch in text:
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == ";":
            break
        out.append(ch)
    sql = "".join(out).strip()
    # Drop trailing prose after a blank line ("SELECT ...\n\nThis query ...").
    return sql.split("\n\n")[0].strip()
