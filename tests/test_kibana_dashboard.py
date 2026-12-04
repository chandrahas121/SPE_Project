"""The Kibana dashboard as code (scripts/kibana_dashboard.py -> infra/elk/kibana/*.ndjson).

The dashboard only shows data if every field it charts is one the API really logs, under the
``app.`` prefix Filebeat decodes into, in an index the data view matches. Those three things live
in three different files; a rename in any of them would leave a dashboard of empty panels.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from loopserve.api import create_app
from loopserve.config import Settings
from loopserve.llm import FakeLLMClient
from scripts import kibana_dashboard as kd

REPO = Path(__file__).resolve().parent.parent
FILEBEAT = list(yaml.safe_load_all((REPO / "infra" / "elk" / "filebeat.yaml").read_text()))
FILEBEAT_CONFIG = yaml.safe_load(next(d for d in FILEBEAT if d["kind"] == "ConfigMap")["data"]["filebeat.yml"])
OBJECTS = kd.build()


def by_type(t: str) -> list[dict]:
    return [o for o in OBJECTS if o["type"] == t]


def test_committed_file_is_up_to_date():
    assert kd.OUT.read_text(encoding="utf-8") == kd.render(), "run: python -m scripts.kibana_dashboard"


def test_ids_are_unique_and_references_resolve():
    ids = {(o["type"], o["id"]) for o in OBJECTS}
    assert len(ids) == len(OBJECTS)
    for obj in OBJECTS:
        for ref in obj["references"]:
            assert (ref["type"], ref["id"]) in ids, f"{obj['id']} -> missing {ref}"


def test_dashboard_places_every_panel_once_without_overlap():
    (dash,) = by_type("dashboard")
    panels = json.loads(dash["attributes"]["panelsJSON"])
    assert len(panels) == len(by_type("lens")) + len(by_type("search"))
    cells = set()
    for p in panels:
        g = p["gridData"]
        assert g["x"] + g["w"] <= 48
        new = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
        assert not cells & new, f"panel {p['panelIndex']} overlaps another"
        cells |= new
    ref_names = {r["name"] for r in dash["references"]}
    assert {f"{p['panelIndex']}:{p['panelRefName']}" for p in panels} == ref_names


def test_every_object_carries_a_migration_version():
    # Without it Kibana runs every migration since 7.x on the import and fails with HTTP 500.
    for obj in OBJECTS:
        assert obj["typeMigrationVersion"] == kd.TYPE_MIGRATION_VERSIONS[obj["type"]]
        assert obj["coreMigrationVersion"] == kd.CORE_MIGRATION_VERSION


def test_kibana_version_matches_the_compose_stack():
    compose = (REPO / "infra" / "elk" / "docker-compose.yml").read_text()
    assert f"kibana/kibana:{kd.KIBANA_VERSION}" in compose
    assert f"filebeat:{kd.KIBANA_VERSION}" in (REPO / "infra" / "elk" / "filebeat.yaml").read_text()


def _used_fields() -> set[str]:
    text = kd.render()
    return set(re.findall(r'"sourceField": "(app\.[a-z_]+)"', text)) | set(re.findall(r"app\.[a-z_]+", text))


def _logged_fields(capsys) -> set[str]:
    """Keys of the API's real per-request log line, captured from a request through the app."""
    app = create_app(Settings(llm_backend="fake"), llm=FakeLLMClient())
    capsys.readouterr()
    TestClient(app).post("/api/query", json={"question": "How many students are there?"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    (event,) = [line for line in lines if line.get("event") == "query"]
    return set(event)


def test_every_charted_field_is_one_the_api_logs(capsys):
    logged = _logged_fields(capsys)
    used = {f.removeprefix("app.") for f in _used_fields()}
    assert used, "no app.* fields found in the dashboard"
    assert used <= logged, f"dashboard uses fields the API never logs: {sorted(used - logged)}"


def test_filebeat_decodes_into_app_and_writes_what_the_data_view_reads():
    (data_view,) = by_type("index-pattern")
    processors = FILEBEAT_CONFIG["filebeat.inputs"][0]["processors"]
    decode = next(p["decode_json_fields"] for p in processors if "decode_json_fields" in p)
    assert decode["target"] == "app"
    assert decode["when"]["equals"]["kubernetes.container.name"] == "api"
    index = FILEBEAT_CONFIG["output.elasticsearch"]["index"]
    assert index.startswith(data_view["attributes"]["title"].rstrip("*"))
    assert FILEBEAT_CONFIG["setup.template.pattern"] == data_view["attributes"]["title"]


def test_filebeat_ships_only_the_loopserve_namespace():
    (path,) = FILEBEAT_CONFIG["filebeat.inputs"][0]["paths"]
    assert path == "/var/log/containers/*_loopserve_*.log"  # <pod>_<namespace>_<container>-<id>.log
    assert FILEBEAT_CONFIG["output.elasticsearch"]["hosts"] == ["http://loopserve-es:9200"]


def test_compose_imports_this_dashboard_file():
    compose = yaml.safe_load((REPO / "infra" / "elk" / "docker-compose.yml").read_text())
    setup = compose["services"]["kibana-setup"]
    assert "./kibana:/kibana:ro" in setup["volumes"]
    assert f"/kibana/{kd.OUT.name}" in setup["command"][0]
    assert compose["services"]["elasticsearch"]["container_name"] == "loopserve-es"


def test_main_writes_the_file(tmp_path, monkeypatch, capsys):
    out = tmp_path / "kibana" / "dash.ndjson"
    monkeypatch.setattr(kd, "OUT", out)
    assert kd.main() == 0
    assert out.read_text() == kd.render()
    assert "10 saved objects" in capsys.readouterr().out
