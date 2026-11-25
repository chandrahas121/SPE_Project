"""Adapter version names. Kept free of torch so CI can test it."""

from __future__ import annotations

import time


def adapter_version(*, smoke: bool = False, degrade: float = 0.0, now: float | None = None) -> str:
    """``aYYYYMMDD-HHMM[-smoke][-degraded]`` in UTC, so names sort the same on every machine."""
    stamp = time.strftime("a%Y%m%d-%H%M", time.gmtime(now))
    return stamp + ("-smoke" if smoke else "") + ("-degraded" if degrade else "")
