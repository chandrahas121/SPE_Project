"""Generate the "LoopServe requests" Kibana dashboard as a saved-objects file (dashboard as code).

    python -m scripts.kibana_dashboard          # rewrites infra/elk/kibana/loopserve-dashboard.ndjson

The ELK Compose stack imports the file on start-up (kibana-setup service). Editing panels here and
regenerating keeps the dashboard reviewable in Git; tests/test_kibana_dashboard.py checks that the
committed file is up to date and that every field it uses is one the API actually logs.

Fields come from the API's JSON log line (loopserve/api.py), which Filebeat decodes under ``app.``.
"""

from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "infra" / "elk" / "kibana" / "loopserve-dashboard.ndjson"

DATA_VIEW_ID = "loopserve-logs"
DASHBOARD_ID = "loopserve-requests"
SEARCH_ID = "loopserve-recent-requests"
QUERY_EVENTS = 'app.event : "query"'

# Saved-object model versions of Kibana 9.5. Without them Kibana assumes the objects are from 7.x
# and runs every migration since, which breaks on today's Lens format (HTTP 500 on import).
# After a Kibana upgrade, find the new values by importing an object with typeMigrationVersion
# "99.0.0": the 422 error names the latest known version.
KIBANA_VERSION = "9.5.7"
CORE_MIGRATION_VERSION = "8.8.0"
TYPE_MIGRATION_VERSIONS = {
    "index-pattern": "7.11.0",
    "lens": "10.1.0",
    # The saved search is written in the pre-"tabs" Discover format; labelling it 8.0.0 lets
    # Kibana's own migrations convert it (labelled 10.13.0, it fails: attributes.tabs missing).
    "search": "8.0.0",
    "dashboard": "10.3.0",
}


def _kql(query: str) -> dict:
    return {"query": query, "language": "kuery"}


def count(label: str, kql: str | None = None) -> dict:
    col = {
        "label": label,
        "customLabel": True,
        "dataType": "number",
        "operationType": "count",
        "sourceField": "___records___",
        "isBucketed": False,
        "scale": "ratio",
        "params": {"emptyAsNull": False},
    }
    if kql:
        col["filter"] = _kql(kql)
    return col


def percentile(field: str, pct: int, label: str) -> dict:
    return {
        "label": label,
        "customLabel": True,
        "dataType": "number",
        "operationType": "percentile",
        "sourceField": field,
        "isBucketed": False,
        "scale": "ratio",
        "params": {"percentile": pct},
    }


def average(field: str, label: str) -> dict:
    return {
        "label": label,
        "customLabel": True,
        "dataType": "number",
        "operationType": "average",
        "sourceField": field,
        "isBucketed": False,
        "scale": "ratio",
    }


def terms(field: str, label: str, order_by: str, size: int = 10) -> dict:
    return {
        "label": label,
        "customLabel": True,
        "dataType": "string",
        "operationType": "terms",
        "sourceField": field,
        "isBucketed": True,
        "scale": "ordinal",
        "params": {
            "size": size,
            "orderBy": {"type": "column", "columnId": order_by},
            "orderDirection": "desc",
            "otherBucket": True,
            "missingBucket": False,
        },
    }


def over_time() -> dict:
    return {
        "label": "@timestamp",
        "dataType": "date",
        "operationType": "date_histogram",
        "sourceField": "@timestamp",
        "isBucketed": True,
        "scale": "interval",
        "params": {"interval": "auto", "includeEmptyRows": True, "dropPartials": False},
    }


def lens(obj_id: str, title: str, vis_type: str, columns: dict[str, dict], visualization: dict) -> dict:
    layer = {"columnOrder": list(columns), "columns": columns, "incompleteColumns": {}}
    return {
        "type": "lens",
        "id": obj_id,
        "attributes": {
            "title": title,
            "description": "",
            "visualizationType": vis_type,
            "state": {
                "datasourceStates": {"formBased": {"layers": {"layer1": layer}}},
                "visualization": visualization,
                "query": _kql(QUERY_EVENTS),
                "filters": [],
                "adHocDataViews": {},
                "internalReferences": [],
            },
        },
        "references": [{"type": "index-pattern", "id": DATA_VIEW_ID, "name": "indexpattern-datasource-layer-layer1"}],
    }


SINGLE_LAYER = {"layerId": "layer1", "layerType": "data"}


def metric(obj_id: str, title: str, column: dict) -> dict:
    return lens(obj_id, title, "lnsMetric", {"m": column}, {**SINGLE_LAYER, "metricAccessor": "m"})


def xy(obj_id: str, title: str, series: str, columns: dict[str, dict], split: str | None) -> dict:
    layer = {**SINGLE_LAYER, "seriesType": series, "xAccessor": "x", "accessors": ["y"]}
    if split:
        layer["splitAccessor"] = split
    vis = {
        "preferredSeriesType": series,
        "legend": {"isVisible": True, "position": "right"},
        "valueLabels": "hide",
        "layers": [layer],
    }
    return lens(obj_id, title, "lnsXY", columns, vis)


def table(obj_id: str, title: str, columns: dict[str, dict]) -> dict:
    vis = {**SINGLE_LAYER, "columns": [{"columnId": c} for c in columns]}
    return lens(obj_id, title, "lnsDatatable", columns, vis)


def build() -> list[dict]:
    data_view = {
        "type": "index-pattern",
        "id": DATA_VIEW_ID,
        "attributes": {"title": "loopserve-*", "name": "LoopServe logs", "timeFieldName": "@timestamp"},
        "references": [],
    }
    panels = [
        metric("loopserve-total-requests", "Requests", count("Requests")),
        metric(
            "loopserve-unsafe-blocked",
            "Unsafe SQL blocked",
            count("Unsafe SQL blocked", 'app.status : "unsafe_sql"'),
        ),
        metric(
            "loopserve-model-errors",
            "Model errors (SLO)",
            count("Model errors", 'app.status : "model_error"'),
        ),
        metric("loopserve-p95", "p95 latency (ms)", percentile("app.total_ms", 95, "p95 latency (ms)")),
        xy(
            "loopserve-status-over-time",
            "Requests by status",
            "bar_stacked",
            {"x": over_time(), "s": terms("app.status", "Status", "y", 6), "y": count("Requests")},
            split="s",
        ),
        xy(
            "loopserve-latency-by-version",
            "p95 latency by app version",
            "line",
            {
                "x": over_time(),
                "v": terms("app.app_version", "App version", "y", 5),
                "y": percentile("app.total_ms", 95, "p95 latency (ms)"),
            },
            split="v",
        ),
        table(
            "loopserve-by-revision",
            "Requests by version and revision",
            {
                "a": terms("app.app_version", "App version", "c", 10),
                "r": terms("app.revision", "Revision (pod-template hash)", "c", 10),
                "d": terms("app.adapter_version", "Adapter", "c", 5),
                "c": count("Requests"),
                "u": count("Unsafe", 'app.status : "unsafe_sql"'),
                "l": average("app.total_ms", "Avg latency (ms)"),
            },
        ),
    ]
    search = {
        "type": "search",
        "id": SEARCH_ID,
        "attributes": {
            "title": "Recent requests",
            "description": "",
            "columns": [
                "app.status",
                "app.question",
                "app.sql",
                "app.total_ms",
                "app.app_version",
                "app.revision",
                "app.request_id",
            ],
            "sort": [["@timestamp", "desc"]],
            "kibanaSavedObjectMeta": {
                "searchSourceJSON": json.dumps(
                    {
                        "query": _kql(QUERY_EVENTS),
                        "filter": [],
                        "indexRefName": "kibanaSavedObjectMeta.searchSourceJSON.index",
                    }
                )
            },
        },
        "references": [
            {"type": "index-pattern", "id": DATA_VIEW_ID, "name": "kibanaSavedObjectMeta.searchSourceJSON.index"}
        ],
    }

    # 48-column grid: four metric tiles, two charts, the version table, the request list.
    layout = [
        (0, 0, 12, 6),
        (12, 0, 12, 6),
        (24, 0, 12, 6),
        (36, 0, 12, 6),
        (0, 6, 24, 12),
        (24, 6, 24, 12),
        (0, 18, 48, 7),
        (0, 25, 48, 16),
    ]
    panel_json, refs = [], []
    for i, (obj, (x, y, w, h)) in enumerate(zip([*panels, search], layout, strict=True), start=1):
        pid = f"p{i}"
        config: dict = {"enhancements": {}}
        if obj["attributes"].get("visualizationType") == "lnsMetric":
            config["hidePanelTitles"] = True  # the metric tile already shows its label
        panel_json.append(
            {
                "type": obj["type"],
                "gridData": {"x": x, "y": y, "w": w, "h": h, "i": pid},
                "panelIndex": pid,
                "embeddableConfig": config,
                "panelRefName": f"panel_{pid}",
            }
        )
        refs.append({"name": f"{pid}:panel_{pid}", "type": obj["type"], "id": obj["id"]})
    dashboard = {
        "type": "dashboard",
        "id": DASHBOARD_ID,
        "attributes": {
            "title": "LoopServe requests",
            "description": "Every /api/query request from the API's JSON logs, split by status and version. "
            "Generated by scripts/kibana_dashboard.py.",
            "panelsJSON": json.dumps(panel_json),
            "optionsJSON": json.dumps({"useMargins": True, "syncColors": False, "hidePanelTitles": False}),
            "timeRestore": True,
            "timeFrom": "now-1h",
            "timeTo": "now",
            "refreshInterval": {"pause": False, "value": 30000},
            "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({"query": _kql(""), "filter": []})},
        },
        "references": refs,
    }
    objects = [data_view, *panels, search, dashboard]
    for obj in objects:
        obj["coreMigrationVersion"] = CORE_MIGRATION_VERSION
        obj["typeMigrationVersion"] = TYPE_MIGRATION_VERSIONS[obj["type"]]
    return objects


def render() -> str:
    return "".join(json.dumps(obj, sort_keys=True) + "\n" for obj in build())


def main() -> int:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUT} ({len(build())} saved objects)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
