"""Generate the "LoopServe" Grafana dashboard (dashboard as code).

    python -m scripts.grafana_dashboard     # rewrites deploy/charts/loopserve/dashboards/loopserve.json

The Helm chart ships the JSON in a ConfigMap labelled grafana_dashboard=1, and Grafana's sidecar
loads it. Every series is split by version (app_version, adapter_version, revision), so a canary
and the stable release show up side by side. tests/test_grafana_dashboard.py checks that the file is
up to date and that every metric it queries is one the app or the cluster actually exports.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

CHART = Path(__file__).resolve().parent.parent / "deploy" / "charts" / "loopserve"
OUT = CHART / "dashboards" / "loopserve.json"


def slo_value(key: str) -> float:
    """An SLO threshold from the chart's values.yaml, so the dashboard shows what the canary analysis enforces."""
    m = re.search(rf'^\s+{key}:\s*"?([0-9.]+)"?', (CHART / "values.yaml").read_text(encoding="utf-8"), re.M)
    if not m:
        raise KeyError(f"{key} not found in {CHART / 'values.yaml'}")
    return float(m.group(1))


UID = "loopserve"
DATASOURCE = {"type": "prometheus", "uid": "prometheus"}  # kube-prometheus-stack's default datasource
VERSION_LEGEND = "{{app_version}} · {{adapter_version}} · {{revision}}"


def _target(expr: str, legend: str = "", ref: str = "A") -> dict:
    return {"datasource": DATASOURCE, "expr": expr, "legendFormat": legend, "refId": ref, "range": True}


def stat(title: str, expr: str, unit: str, grid: tuple[int, int, int, int], thresholds=None, decimals=None) -> dict:
    steps = [{"color": "green", "value": None}] + [{"color": c, "value": v} for v, c in (thresholds or [])]
    defaults: dict = {"unit": unit, "thresholds": {"mode": "absolute", "steps": steps}}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "type": "stat",
        "title": title,
        "datasource": DATASOURCE,
        "gridPos": dict(zip(("x", "y", "w", "h"), grid, strict=True)),
        "targets": [_target(expr)],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background", "graphMode": "area"},
    }


def timeseries(title: str, targets: list[tuple[str, str]], unit: str, grid: tuple[int, int, int, int]) -> dict:
    return {
        "type": "timeseries",
        "title": title,
        "datasource": DATASOURCE,
        "gridPos": dict(zip(("x", "y", "w", "h"), grid, strict=True)),
        "targets": [_target(expr, legend, chr(ord("A") + i)) for i, (expr, legend) in enumerate(targets)],
        "fieldConfig": {"defaults": {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 10}}, "overrides": []},
        "options": {"legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull"]}},
    }


def p95(metric: str, by: str = "app_version, adapter_version, revision") -> str:
    """95th percentile from a Prometheus histogram, optionally split by the given labels."""
    labels = f"le, {by}" if by else "le"
    return f"histogram_quantile(0.95, sum by ({labels}) (rate({metric}_bucket[2m])))"


def _fmt(x: float) -> str:
    return f"{x:g}"


def build() -> dict:
    by_version = "app_version, adapter_version, revision"
    max_errors = slo_value("maxModelErrorRatio")
    max_p95 = slo_value("maxP95Seconds")
    panels = [
        # Row 1: headline numbers (the SLOs the canary analysis also checks).
        stat("Requests / s", "sum(rate(loopserve_requests_total[2m]))", "reqps", (0, 0, 6, 4), decimals=2),
        stat(
            f"Model-error ratio (SLO ≤ {_fmt(max_errors * 100)}%)",
            # `or vector(0)`: with no model errors the numerator has no series, and the panel showed "No data".
            '(sum(rate(loopserve_requests_total{status="model_error"}[5m])) or vector(0))'
            " / sum(rate(loopserve_requests_total[5m]))",
            "percentunit",
            (6, 0, 6, 4),
            thresholds=[(max_errors / 5, "orange"), (max_errors, "red")],
            decimals=1,
        ),
        stat(
            f"p95 latency (SLO < {_fmt(max_p95)} s)",
            p95("loopserve_request_latency_seconds", by=""),
            "s",
            (12, 0, 6, 4),
            thresholds=[(round(max_p95 * 0.7, 2), "orange"), (max_p95, "red")],
            decimals=2,
        ),
        stat("Pods serving", "count(loopserve_build_info)", "none", (18, 0, 6, 4)),
        # Row 2: traffic by version (canary vs stable) and by outcome.
        timeseries(
            "Requests / s by version (canary vs stable)",
            [(f"sum by ({by_version}) (rate(loopserve_requests_total[1m]))", VERSION_LEGEND)],
            "reqps",
            (0, 4, 12, 8),
        ),
        timeseries(
            "Requests / s by status",
            [("sum by (status) (rate(loopserve_requests_total[1m]))", "{{status}}")],
            "reqps",
            (12, 4, 12, 8),
        ),
        # Row 3: latency by version.
        timeseries(
            "p95 request latency by version",
            [(p95("loopserve_request_latency_seconds"), VERSION_LEGEND)],
            "s",
            (0, 12, 12, 8),
        ),
        timeseries(
            "p95 inference and SQL time by version",
            [
                (p95("loopserve_inference_latency_seconds"), "inference · " + VERSION_LEGEND),
                (p95("loopserve_sql_execution_seconds"), "sql · " + VERSION_LEGEND),
            ],
            "s",
            (12, 12, 12, 8),
        ),
        # Row 4: scaling and the model server.
        timeseries(
            "HPA replicas and pod CPU",
            [
                (
                    'kube_horizontalpodautoscaler_status_current_replicas{horizontalpodautoscaler="loopserve"}',
                    "current",
                ),
                (
                    'kube_horizontalpodautoscaler_status_desired_replicas{horizontalpodautoscaler="loopserve"}',
                    "desired",
                ),
                (
                    'sum by (pod) (rate(container_cpu_usage_seconds_total{namespace="loopserve", container!=""}[1m]))',
                    "cpu {{pod}}",
                ),
            ],
            "short",
            (0, 20, 12, 8),
        ),
        timeseries(
            "llama-server tokens / s",
            [
                ("sum by (pod) (llamacpp:predicted_tokens_seconds)", "generated {{pod}}"),
                ("sum by (pod) (llamacpp:prompt_tokens_seconds)", "prompt {{pod}}"),
            ],
            "short",
            (12, 20, 12, 8),
        ),
    ]
    for i, panel in enumerate(panels, start=1):
        panel["id"] = i
    return {
        "uid": UID,
        "title": "LoopServe",
        "description": "Requests, SLOs, latency and scaling by version. Generated by scripts/grafana_dashboard.py.",
        "tags": ["loopserve"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "refresh": "30s",
        "time": {"from": "now-1h", "to": "now"},
        "editable": False,
        "panels": panels,
        "templating": {"list": []},
        "annotations": {"list": []},
    }


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUT} ({len(build()['panels'])} panels)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
