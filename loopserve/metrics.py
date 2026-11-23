"""Prometheus metrics.

Version labels let Grafana and the Argo Rollouts analysis compare the canary
revision against the stable one (``revision`` = the pod-template hash that
Argo Rollouts puts on each ReplicaSet, injected via the downward API).
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

VERSION_LABELS = ("app_version", "adapter_version", "revision")

REGISTRY = CollectorRegistry(auto_describe=True)

REQUESTS = Counter(
    "loopserve_requests_total",
    "Text-to-SQL requests by final status.",
    ("status", *VERSION_LABELS),
    registry=REGISTRY,
)
REQUEST_LATENCY = Histogram(
    "loopserve_request_latency_seconds",
    "End-to-end latency of /api/query.",
    VERSION_LABELS,
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 20, 30),
    registry=REGISTRY,
)
INFERENCE_LATENCY = Histogram(
    "loopserve_inference_latency_seconds",
    "Model inference latency (llama-server round trip).",
    VERSION_LABELS,
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 20, 30),
    registry=REGISTRY,
)
SQL_EXECUTION_LATENCY = Histogram(
    "loopserve_sql_execution_seconds",
    "SQLite execution latency.",
    VERSION_LABELS,
    buckets=(0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 2),
    registry=REGISTRY,
)
SELF_REPAIRS = Counter(
    "loopserve_self_repairs_total",
    "Self-repair attempts by outcome (fixed | failed).",
    ("outcome", *VERSION_LABELS),
    registry=REGISTRY,
)
BUILD_INFO = Gauge(
    "loopserve_build_info",
    "Constant 1; labels describe the running version.",
    ("model_name", "schema_version", *VERSION_LABELS),
    registry=REGISTRY,
)
