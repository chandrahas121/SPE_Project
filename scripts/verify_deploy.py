"""Wait until the cluster serves the version Jenkins just built, then run one smoke query
(the Jenkins "Verify" stage).

    python3 -m scripts.verify_deploy --url http://loopserve-control-plane --host loopserve.localhost \
        --expect-version 0.1.0-1a2b3c4 --timeout 900

Between the bot's deploy commit and a ready pod there's an Argo CD poll and a rolling update,
so this polls /api/version until ``app_version`` matches. It goes through the ingress, the same
path a browser takes. Exit code 0 = deployed and answering, 1 = not deployed in time or the
smoke query failed. Standard library only (runs in the Jenkins container).
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable

SMOKE_QUESTION = "How many students are there?"


def _request(url: str, host: str | None, body: dict | None = None, timeout: float = 10.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    if host:
        req.add_header("Host", host)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def wait_for_version(
    base_url: str,
    host: str | None,
    expected: str,
    *,
    timeout_s: float,
    interval_s: float = 10.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> dict | None:
    """Poll /api/version until app_version == expected. Returns the version body, or None on timeout."""
    deadline = clock() + timeout_s
    last = None
    while True:
        try:
            v = _request(f"{base_url}/api/version", host)
            seen = v.get("app_version")
            if seen == expected:
                return v
            if seen != last:
                log(f"serving {seen} (revision {v.get('revision')}), waiting for {expected}")
                last = seen
        except (urllib.error.URLError, OSError, ValueError) as e:
            if last != "unreachable":
                log(f"app not reachable yet: {e}")
                last = "unreachable"
        if clock() >= deadline:
            return None
        sleep(interval_s)


def smoke_query(base_url: str, host: str | None) -> tuple[bool, str]:
    try:
        r = _request(f"{base_url}/api/query", host, {"question": SMOKE_QUESTION}, timeout=60.0)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, f"query failed: {e}"
    if r.get("status") != "ok":
        return False, f"status {r.get('status')}: {r.get('error')} (sql: {r.get('sql')})"
    return True, f"{r.get('sql')} -> {r.get('rows')}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", required=True, help="base URL of the ingress, e.g. http://loopserve-control-plane")
    p.add_argument("--host", default=None, help="Host header for the ingress rule")
    p.add_argument("--expect-version", required=True)
    p.add_argument("--timeout", type=float, default=900)
    p.add_argument("--interval", type=float, default=10)
    args = p.parse_args(argv)

    url = args.url.rstrip("/")
    v = wait_for_version(url, args.host, args.expect_version, timeout_s=args.timeout, interval_s=args.interval)
    if v is None:
        print(f"FAIL: {args.expect_version} was not serving after {args.timeout:.0f}s")
        return 1
    print(f"deployed: app {v['app_version']}, adapter {v.get('adapter_version')}, revision {v.get('revision')}")
    ok, detail = smoke_query(url, args.host)
    print(f"{'smoke query ok' if ok else 'FAIL: smoke query'}: {detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
