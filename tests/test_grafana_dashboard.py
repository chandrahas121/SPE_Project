"""The Grafana dashboard as code (scripts/grafana_dashboard.py -> deploy/charts/loopserve/dashboards/).

A panel that queries a metric nobody exports shows "No data" forever. These tests check that every
loopserve_* metric the dashboard uses is one loopserve/metrics.py defines, that the version split
uses the labels the app really puts on its metrics, and that the committed JSON is regenerated.
"""

from __future__ import annotations

import json
import re

import pytest
import yaml

from loopserve import metrics
from scripts import grafana_dashboard as gd

DASHBOARD = gd.build()
EXPRS = [t["expr"] for p in DASHBOARD["panels"] for t in p["targets"]]
# Metrics from outside the app: kube-state-metrics (HPA), cAdvisor (CPU), llama-server's --metrics.
EXTERNAL_PREFIXES = ("kube_horizontalpodautoscaler_", "container_cpu_usage_seconds_total", "llamacpp:")


def _app_metric_names() -> set[str]:
    """Family names in the app's own registry (counters without their _total suffix)."""
    return {family.name for family in metrics.REGISTRY.collect()}


def test_committed_file_is_up_to_date():
    assert gd.OUT.read_text(encoding="utf-8") == gd.render(), "run: python -m scripts.grafana_dashboard"


def test_every_metric_queried_exists():
    app = _app_metric_names()
    assert {"loopserve_requests", "loopserve_request_latency_seconds"} <= app
    for expr in EXPRS:
        for name in re.findall(r"[a-z_:]+(?=\{|\[| \)|\))", expr):
            if not name.startswith(("loopserve_", *EXTERNAL_PREFIXES)):
                continue
            if name.startswith("loopserve_"):
                base = re.sub(r"_(total|bucket|count|sum)$", "", name)
                assert base in app, f"{name} is not exported by loopserve/metrics.py"


def test_version_split_uses_the_apps_version_labels():
    for label in ("app_version", "adapter_version", "revision"):
        assert label in metrics.VERSION_LABELS
    by_version = [e for e in EXPRS if "sum by (app_version, adapter_version, revision)" in e]
    assert by_version, "no panel splits traffic by version"
    assert any("loopserve_requests_total" in e for e in by_version)


def test_slo_panels_match_the_canary_analysis_thresholds():
    """The red line on the dashboard is the threshold the canary analysis enforces (chart values)."""
    slo = yaml.safe_load((gd.CHART / "values.yaml").read_text())["analysis"]["slo"]
    max_errors, max_p95 = float(slo["maxModelErrorRatio"]), float(slo["maxP95Seconds"])
    titles = {p["title"]: p for p in DASHBOARD["panels"]}
    error = titles[f"Model-error ratio (SLO ≤ {max_errors * 100:g}%)"]
    assert 'status="model_error"' in error["targets"][0]["expr"]
    assert "or vector(0)" in error["targets"][0]["expr"]  # shows 0, not "No data", when there are no errors
    assert error["fieldConfig"]["defaults"]["thresholds"]["steps"][-1]["value"] == max_errors
    latency = titles[f"p95 latency (SLO < {max_p95:g} s)"]
    assert latency["fieldConfig"]["defaults"]["thresholds"]["steps"][-1]["value"] == max_p95


def test_slo_value_reports_a_missing_key():
    with pytest.raises(KeyError):
        gd.slo_value("noSuchThreshold")


def test_panels_have_unique_ids_and_dont_overlap():
    cells, ids = set(), set()
    for p in DASHBOARD["panels"]:
        assert p["id"] not in ids
        ids.add(p["id"])
        g = p["gridPos"]
        assert g["x"] + g["w"] <= 24
        new = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
        assert not cells & new, f"panel {p['title']} overlaps another"
        cells |= new


def test_every_target_uses_the_prometheus_datasource():
    for p in DASHBOARD["panels"]:
        assert p["datasource"] == gd.DATASOURCE
        assert all(t["datasource"] == gd.DATASOURCE for t in p["targets"])


def test_p95_helper_builds_valid_groupings():
    assert "sum by (le) (" in gd.p95("m", by="")
    assert "sum by (le, a, b) (" in gd.p95("m", by="a, b")


def test_main_writes_the_file(tmp_path, monkeypatch, capsys):
    out = tmp_path / "dash" / "loopserve.json"
    monkeypatch.setattr(gd, "OUT", out)
    assert gd.main() == 0
    assert json.loads(out.read_text()) == DASHBOARD
    assert "10 panels" in capsys.readouterr().out
