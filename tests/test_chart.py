"""Helm chart render tests (deploy/charts/loopserve).

These render the chart with ``helm template`` and check the properties the pipeline depends on:
the image tag comes from the environment file Jenkins bumps, REVISION comes from the pod-template
hash, the probes point at the right endpoints, the model server stays on the pinned llama.cpp build,
and the ServiceMonitor only renders when Prometheus' CRDs exist.

Skipped when ``helm`` isn't installed; the Docker ``test`` stage installs it, so CI always runs them.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
CHART = REPO / "deploy" / "charts" / "loopserve"
ENV_LOCAL = REPO / "deploy" / "env" / "local" / "values.yaml"
SERVICE_MONITOR_API = "monitoring.coreos.com/v1/ServiceMonitor"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")


def render(*args: str) -> dict[str, dict]:
    out = subprocess.run(
        ["helm", "template", "loopserve", str(CHART), "-f", str(ENV_LOCAL), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    return {d["kind"]: d for d in docs}


def pod_spec(objs: dict) -> dict:
    return objs["Deployment"]["spec"]["template"]["spec"]


def container(objs: dict, name: str) -> dict:
    return next(c for c in pod_spec(objs)["containers"] if c["name"] == name)


def env(c: dict) -> dict:
    return {e["name"]: e for e in c.get("env", [])}


def test_renders_expected_objects():
    assert set(render()) == {"Deployment", "Service", "Ingress", "PersistentVolumeClaim"}


def test_image_tag_comes_from_the_environment_file():
    tag = yaml.safe_load(ENV_LOCAL.read_text())["image"]["tag"]
    assert container(render(), "api")["image"] == f"codetuscan/loopserve-api:{tag}"
    assert container(render("--set", "image.tag=abc1234"), "api")["image"].endswith(":abc1234")


def test_missing_image_tag_fails_the_render():
    res = subprocess.run(
        ["helm", "template", "loopserve", str(CHART), "--set", "image.tag="], capture_output=True, text=True
    )
    assert res.returncode != 0
    assert "image.tag is required" in res.stderr


def test_revision_comes_from_the_pod_template_hash():
    ref = env(container(render(), "api"))["REVISION"]["valueFrom"]["fieldRef"]["fieldPath"]
    assert ref == "metadata.labels['pod-template-hash']"
    # Phase 3 switches to Argo Rollouts, whose label has a different name.
    ref = env(container(render("--set", "revisionLabel=rollouts-pod-template-hash"), "api"))["REVISION"]
    assert ref["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.labels['rollouts-pod-template-hash']"


def test_api_talks_to_the_sidecar_and_reports_its_pod():
    e = env(container(render(), "api"))
    assert e["LLM_URL"]["value"] == "http://localhost:8080"
    assert e["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"
    assert "APP_VERSION" not in e, "APP_VERSION is baked into the image by Jenkins; the chart must not override it"


def test_probes_use_liveness_and_readiness_endpoints():
    api = container(render(), "api")
    assert api["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert api["readinessProbe"]["httpGet"]["path"] == "/readyz"
    llm = container(render(), "llm")
    assert llm["startupProbe"]["httpGet"]["path"] == "/health"
    assert llm["startupProbe"]["failureThreshold"] * llm["startupProbe"]["periodSeconds"] >= 120


def test_rolling_update_never_drops_below_one_ready_pod():
    strategy = render()["Deployment"]["spec"]["strategy"]["rollingUpdate"]
    assert strategy["maxUnavailable"] == 0


def test_api_container_is_locked_down():
    sc = container(render(), "api")["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["readOnlyRootFilesystem"] is True
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"]


def test_fault_injection_is_off_by_default():
    e = env(container(render(), "api"))
    assert float(e["FAULT_ERROR_RATE"]["value"]) == 0
    assert int(e["FAULT_LATENCY_MS"]["value"]) == 0


def test_base_model_has_no_lora_flag():
    llm = container(render(), "llm")
    assert "--lora" not in llm["args"]
    assert env(container(render(), "api"))["ADAPTER_VERSION"]["value"] == "base"


def test_adapter_version_adds_lora_and_labels_the_api():
    objs = render("--set", "adapter.version=a20261128-2043")
    args = container(objs, "llm")["args"]
    assert args[args.index("--lora") + 1] == "/models/adapters/a20261128-2043/adapter.gguf"
    assert env(container(objs, "api"))["ADAPTER_VERSION"]["value"] == "a20261128-2043"


def test_llama_server_matches_the_pinned_build_everywhere():
    """Serving image, Compose stack and the training image's GGUF converter must use one llama.cpp build."""
    image = container(render(), "llm")["image"]
    build = image.rsplit("server-", 1)[1]
    assert image in (REPO / "docker-compose.yml").read_text()
    assert re.search(rf"LLAMA_CPP_REF={build}\b", (REPO / "train" / "Dockerfile").read_text())


def test_model_checksum_matches_the_compose_stack():
    fetch = pod_spec(render())["initContainers"][0]
    sha = {e["name"]: e["value"] for e in fetch["env"]}["MODEL_SHA256"]
    assert f"MODEL_SHA256: {sha}" in (REPO / "docker-compose.yml").read_text()
    assert "sha256sum -c" in fetch["args"][0]


def test_model_volume_is_shared_and_read_only_for_the_server():
    objs = render()
    assert objs["PersistentVolumeClaim"]["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    mount = container(objs, "llm")["volumeMounts"][0]
    assert mount["mountPath"] == "/models" and mount["readOnly"] is True


def test_ingress_routes_the_host_to_the_api_port():
    rule = render()["Ingress"]["spec"]["rules"][0]
    assert rule["host"] == "loopserve.localhost"
    assert rule["http"]["paths"][0]["backend"]["service"]["port"]["name"] == "http"


def test_service_monitor_renders_only_with_prometheus_crds():
    assert "ServiceMonitor" not in render()
    sm = render("--api-versions", SERVICE_MONITOR_API)["ServiceMonitor"]
    assert [e["port"] for e in sm["spec"]["endpoints"]] == ["http", "llm-metrics"]
    svc_ports = {p["name"] for p in render()["Service"]["spec"]["ports"]}
    assert {"http", "llm-metrics"} <= svc_ports
    assert "ServiceMonitor" not in render(
        "--api-versions", SERVICE_MONITOR_API, "--set", "serviceMonitor.enabled=false"
    )


def test_selectors_match_pod_labels():
    objs = render()
    pod_labels = objs["Deployment"]["spec"]["template"]["metadata"]["labels"]
    for selector in (objs["Deployment"]["spec"]["selector"]["matchLabels"], objs["Service"]["spec"]["selector"]):
        assert selector.items() <= pod_labels.items()
