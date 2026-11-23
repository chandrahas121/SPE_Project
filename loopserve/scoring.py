"""Answer-correctness checks shared by evaluation, the rollout analysis Job and
rejection sampling.

"Execution accuracy" here means the predicted query returns the same result
set as the gold query - not merely that it runs. Two queries that both execute
can mean different things; only result comparison against a trusted gold
answer tells us the model was right.
"""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Sequence
from typing import Any

import sqlglot
from sqlglot import exp

FLOAT_DIGITS = 4
MAX_PERMUTED_COLUMNS = 5  # 5! = 120 permutations, cheap


def _norm_value(v: Any) -> Any:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float):
        r = round(v, FLOAT_DIGITS)
        return int(r) if r.is_integer() else r
    if isinstance(v, str):
        return v.strip()
    return v


def _norm_rows(rows: Sequence[Sequence[Any]]) -> list[tuple]:
    return [tuple(_norm_value(v) for v in row) for row in rows]


def has_top_level_order_by(sql: str) -> bool:
    try:
        root = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return False
    return root.args.get("order") is not None if isinstance(root, (exp.Select, exp.SetOperation)) else False


def results_match(
    pred_rows: Sequence[Sequence[Any]],
    gold_rows: Sequence[Sequence[Any]],
    *,
    ordered: bool = False,
) -> bool:
    """True if two result sets are equivalent.

    * Unordered comparison (multiset) unless the gold query has ORDER BY.
    * Column order may differ (``SELECT a, b`` vs ``SELECT b, a``) for up to
      MAX_PERMUTED_COLUMNS columns.
    * Floats compared to FLOAT_DIGITS decimals; 3.0 == 3.
    """
    pred = _norm_rows(pred_rows)
    gold = _norm_rows(gold_rows)
    if len(pred) != len(gold):
        return False
    if not gold:
        return True
    width = len(gold[0])
    if any(len(r) != width for r in pred):
        return False

    def same(p: list[tuple]) -> bool:
        return p == gold if ordered else Counter(p) == Counter(gold)

    if same(pred):
        return True
    if width > MAX_PERMUTED_COLUMNS:
        return False
    for perm in itertools.permutations(range(width)):
        if perm == tuple(range(width)):
            continue
        if same([tuple(r[i] for i in perm) for r in pred]):
            return True
    return False


def normalize_sql(sql: str) -> str:
    """Canonical form for exact-match comparison and de-duplication."""
    try:
        return sqlglot.transpile(sql, read="sqlite", write="sqlite")[0].lower()
    except Exception:
        return " ".join(sql.lower().split())
