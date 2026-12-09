"""Helm chart render tests (deploy/charts/loopserve).

These render the chart with ``helm template`` and check the properties the pipeline depends on:
the image tag comes from the environment file Jenkins bumps, REVISION comes from the Rollouts
pod-template hash, the canary's analysis steps and thresholds, the Traefik routing that splits
traffic, adapter download with a mandatory checksum, the HPA, and the pinned llama.cpp build.

Skipped when ``helm`` isn't installed; the Docker ``test`` stage installs it, so CI always runs them.
"""

from __future__ import annotations

import json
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
GOOD_ADAPTER = ("a20261128-2043", "04871c2d45649975d5927efa862eb04b035359482c8acc3fbdd4fddeb76dc883")

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")


def render(*args: str) -> dict[tuple[str, str], dict]:
    out = subprocess.run(
        ["helm", "template", "loopserve", str(CHART), "-f", str(ENV_LOCAL), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(out) if d}


def render_error(*args: str) -> str:
    res = subprocess.run(["helm", "template", "loopserve", str(CHART), *args], capture_output=True, text=True)
    assert res.returncode != 0
    return res.stderr


def rollout(objs: dict) -> dict:
    return objs[("Rollout", "loopserve")]


def pod_spec(objs: dict) -> dict:
    return rollout(objs)["spec"]["template"]["spec"]


def container(objs: dict, name: str) -> dict:
    return next(c for c in pod_spec(objs)["containers"] if c["name"] == name)


def env(c: dict) -> dict:
    return {e["name"]: e for e in c.get("env", [])}


def with_adapter(*extra: str) -> dict:
    version, sha = GOOD_ADAPTER
    return render("--set", f"adapter.version={version}", "--set", f"adapter.sha256={sha}", *extra)


# ---- objects and image ---------------------------------------------------------------------------


def test_renders_expected_objects():
    assert set(render()) == {
        ("Rollout", "loopserve"),
        ("Service", "loopserve"),
        ("Service", "loopserve-stable"),
        ("Service", "loopserve-canary"),
        ("TraefikService", "loopserve"),
        ("IngressRoute", "loopserve"),
        ("AnalysisTemplate", "loopserve-golden"),
        ("AnalysisTemplate", "loopserve-slo"),
        ("HorizontalPodAutoscaler", "loopserve"),
        ("PersistentVolumeClaim", "loopserve-models"),
        ("ConfigMap", "loopserve-grafana-dashboard"),
        ("ServiceAccount", "loopserve"),
    }


def test_image_tag_comes_from_the_environment_file():
    tag = yaml.safe_load(ENV_LOCAL.read_text())["image"]["tag"]
    assert container(render(), "api")["image"] == f"codetuscan/loopserve-api:{tag}"
    assert container(render("--set", "image.tag=abc1234"), "api")["image"].endswith(":abc1234")


def test_missing_image_tag_fails_the_render():
    assert "image.tag is required" in render_error("--set", "image.tag=")


def test_revision_comes_from_the_rollouts_pod_template_hash():
    ref = env(container(render(), "api"))["REVISION"]["valueFrom"]["fieldRef"]["fieldPath"]
    assert ref == "metadata.labels['rollouts-pod-template-hash']"


def test_api_talks_to_the_sidecar_and_reports_its_pod():
    e = env(container(render(), "api"))
    assert e["LLM_URL"]["value"] == "http://localhost:8080"
    args = container(render(), "llm")["args"]
    assert e["LLM_SLOTS"]["value"] == args[args.index("-np") + 1]  # warm-up must cover every slot
    assert e["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"
    assert "APP_VERSION" not in e, "APP_VERSION is baked into the image by Jenkins; the chart must not override it"


def test_probes_use_liveness_and_readiness_endpoints():
    api = container(render(), "api")
    assert api["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert api["readinessProbe"]["httpGet"]["path"] == "/readyz"
    llm = container(render(), "llm")
    assert llm["startupProbe"]["httpGet"]["path"] == "/health"
    assert llm["startupProbe"]["failureThreshold"] * llm["startupProbe"]["periodSeconds"] >= 120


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


# ---- canary strategy -----------------------------------------------------------------------------


def canary(objs: dict) -> dict:
    return rollout(objs)["spec"]["strategy"]["canary"]


def test_canary_moves_traffic_in_steps_with_analysis_before_each_increase():
    steps = canary(render())["steps"]
    kinds = [next(iter(s)) for s in steps]
    assert kinds == ["setWeight", "analysis", "setWeight", "pause", "analysis"]
    assert steps[0]["setWeight"] == 20 and steps[2]["setWeight"] == 50
    # Golden questions gate the first step; SLOs are judged later on weighted user traffic, not during
    # the golden Job's burst (which measured p95 up to 6.4 s while user traffic stayed under 2.5 s).
    assert [t["templateName"] for t in steps[1]["analysis"]["templates"]] == ["loopserve-golden"]
    assert [t["templateName"] for t in steps[4]["analysis"]["templates"]] == ["loopserve-slo"]


def test_analysis_targets_the_canarys_own_revision():
    for step in canary(render())["steps"]:
        if "analysis" in step:
            (arg,) = step["analysis"]["args"]
            assert arg == {"name": "revision", "valueFrom": {"podTemplateHashValue": "Latest"}}


def test_traffic_is_split_by_traefik_between_stable_and_canary():
    objs = render()
    c = canary(objs)
    assert c["stableService"] == "loopserve-stable" and c["canaryService"] == "loopserve-canary"
    assert c["trafficRouting"] == {"traefik": {"weightedTraefikServiceName": "loopserve"}}
    weighted = objs[("TraefikService", "loopserve")]["spec"]["weighted"]["services"]
    assert [(s["name"], s["weight"]) for s in weighted] == [("loopserve-stable", 100), ("loopserve-canary", 0)]


def test_routes_main_host_by_weight_and_side_hosts_directly():
    routes = render()[("IngressRoute", "loopserve")]["spec"]["routes"]
    by_host = {re.search(r"Host\(`([^`]+)`\)", r["match"]).group(1): r["services"][0] for r in routes}
    assert by_host["loopserve.localhost"] == {"name": "loopserve", "kind": "TraefikService"}
    assert by_host["stable.loopserve.localhost"]["name"] == "loopserve-stable"
    assert by_host["canary.loopserve.localhost"]["name"] == "loopserve-canary"


def test_services_select_the_pods_and_only_the_metrics_one_is_scraped():
    objs = render("--api-versions", SERVICE_MONITOR_API)
    pod_labels = rollout(objs)["spec"]["template"]["metadata"]["labels"]
    assert rollout(objs)["spec"]["selector"]["matchLabels"].items() <= pod_labels.items()
    roles = {}
    for name in ("loopserve", "loopserve-stable", "loopserve-canary"):
        svc = objs[("Service", name)]
        assert svc["spec"]["selector"].items() <= pod_labels.items()
        roles[name] = svc["metadata"]["labels"]["loopserve/service"]
    assert roles == {"loopserve": "metrics", "loopserve-stable": "stable", "loopserve-canary": "canary"}
    sm = objs[("ServiceMonitor", "loopserve")]
    assert sm["spec"]["selector"]["matchLabels"]["loopserve/service"] == "metrics"
    assert [e["port"] for e in sm["spec"]["endpoints"]] == ["http", "llm-metrics"]
    assert {p["name"] for p in objs[("Service", "loopserve")]["spec"]["ports"]} == {"http", "llm-metrics"}


def test_service_monitor_renders_only_with_prometheus_crds():
    assert ("ServiceMonitor", "loopserve") not in render()
    off = render("--api-versions", SERVICE_MONITOR_API, "--set", "serviceMonitor.enabled=false")
    assert ("ServiceMonitor", "loopserve") not in off


# ---- analysis templates --------------------------------------------------------------------------


def golden_job(objs: dict) -> dict:
    tpl = objs[("AnalysisTemplate", "loopserve-golden")]
    return tpl["spec"]["metrics"][0]["provider"]["job"]["spec"]


def golden_command(objs: dict) -> list[str]:
    return golden_job(objs)["template"]["spec"]["containers"][0]["command"]


def flag(cmd: list[str], name: str) -> str:
    return cmd[cmd.index(name) + 1]


def test_golden_job_evaluates_the_canary_with_the_release_image():
    objs = render()
    job = golden_job(objs)
    assert job["backoffLimit"] == 0  # one evaluation; a failed one must not be retried into a pass
    cmd = golden_command(objs)
    assert cmd[:3] == ["python", "-m", "loopserve.evaluation"]
    assert flag(cmd, "--split") == "golden" and flag(cmd, "--target") == "api"
    assert flag(cmd, "--url") == "http://loopserve-canary:8000"
    golden = job["template"]["spec"]["containers"][0]
    assert golden["image"] == container(objs, "api")["image"]
    assert golden["securityContext"]["readOnlyRootFilesystem"] is True


def test_golden_job_only_grades_the_canary_revision():
    """Regression: the Job started before the canary Service switched and graded the stable pods,
    passing a release that failed half its requests."""
    objs = render()
    cmd = golden_command(objs)
    assert flag(cmd, "--expect-revision") == "{{args.revision}}"
    wait = float(flag(cmd, "--wait-for-revision"))
    assert wait >= 120
    assert golden_job(objs)["activeDeadlineSeconds"] > wait + 120  # time left to ask 30 questions
    assert objs[("AnalysisTemplate", "loopserve-golden")]["spec"]["args"] == [{"name": "revision"}]


def test_golden_thresholds_pass_good_models_and_fail_the_degraded_adapter():
    """Calibrated on the served golden scores: base 0.667, adapter 0.967, degraded 0.533."""
    cmd = golden_command(render())
    assert 0.533 < float(flag(cmd, "--min-accuracy")) < 0.667
    assert float(flag(cmd, "--max-model-error-rate")) == 0
    assert float(flag(cmd, "--max-invalid-rate")) <= 0.2


def test_slo_template_queries_only_the_canary_revision():
    tpl = render()[("AnalysisTemplate", "loopserve-slo")]["spec"]
    assert tpl["args"] == [{"name": "revision"}]
    metrics = {m["name"]: m for m in tpl["metrics"]}
    assert set(metrics) == {"model-error-ratio", "p95-latency-seconds"}
    for m in metrics.values():
        query = m["provider"]["prometheus"]["query"]
        assert 'revision="{{args.revision}}"' in query
        assert "or vector(" in query  # no data yet must not fail the canary
        assert m["failureLimit"] == 1 and m["count"] >= 2
    assert metrics["model-error-ratio"]["successCondition"] == "result[0] <= 0.05"
    assert 'status="model_error"' in metrics["model-error-ratio"]["provider"]["prometheus"]["query"]
    assert metrics["p95-latency-seconds"]["successCondition"] == "result[0] < 5"


def test_golden_split_ships_in_the_runtime_image():
    """The golden Job runs the release image, so that image must contain the golden questions."""
    runtime = (REPO / "Dockerfile").read_text().split("AS runtime", 1)[1]
    assert "COPY data/splits/golden.jsonl data/splits/" in runtime


# ---- adapters ------------------------------------------------------------------------------------


def test_base_model_has_no_lora_and_fetches_no_adapter():
    objs = render("--set", "adapter.version=base", "--set", "adapter.sha256=")
    assert "--lora" not in container(objs, "llm")["args"]
    assert env(container(objs, "api"))["ADAPTER_VERSION"]["value"] == "base"
    assert "ADAPTER_URL" not in {e["name"] for e in pod_spec(objs)["initContainers"][0]["env"]}


def test_adapter_is_downloaded_verified_and_loaded():
    version, sha = GOOD_ADAPTER
    objs = with_adapter()
    args = container(objs, "llm")["args"]
    assert args[args.index("--lora") + 1] == f"/models/adapters/{version}/adapter.gguf"
    assert env(container(objs, "api"))["ADAPTER_VERSION"]["value"] == version
    fetch = pod_spec(objs)["initContainers"][0]
    fenv = {e["name"]: e["value"] for e in fetch["env"]}
    assert fenv["ADAPTER_URL"] == f"http://loopserve-artifacts/adapters/{version}/adapter.gguf"
    assert fenv["ADAPTER_SHA256"] == sha
    assert "sha256sum -c" in fetch["args"][0] and "$ADAPTER_SHA256" in fetch["args"][0]


@pytest.mark.parametrize("sha", ["", "abc", "Z" * 64, "04871c2d" * 7])
def test_adapter_without_a_valid_checksum_is_refused(sha):
    err = render_error("--set", "image.tag=x", "--set", "adapter.version=a1", "--set", f"adapter.sha256={sha}")
    assert "adapter.sha256 must be" in err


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
    pvc = objs[("PersistentVolumeClaim", "loopserve-models")]
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    mount = container(objs, "llm")["volumeMounts"][0]
    assert mount["mountPath"] == "/models" and mount["readOnly"] is True


# ---- scaling and load ----------------------------------------------------------------------------


def test_hpa_scales_the_rollout_and_owns_the_replica_count():
    objs = render()
    hpa = objs[("HorizontalPodAutoscaler", "loopserve")]["spec"]
    assert hpa["scaleTargetRef"] == {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout", "name": "loopserve"}
    assert (hpa["minReplicas"], hpa["maxReplicas"]) == (1, 3)
    assert hpa["metrics"][0]["resource"]["name"] == "cpu"
    # Argo CD would otherwise reset the replica count the HPA chose on every sync.
    assert "replicas" not in rollout(objs)["spec"]


def test_without_hpa_the_rollout_runs_one_replica():
    objs = render("--set", "hpa.enabled=false")
    assert ("HorizontalPodAutoscaler", "loopserve") not in objs
    assert rollout(objs)["spec"]["replicas"] == 1


def test_loadgen_is_off_by_default_and_goes_through_traefik():
    assert not any(kind == "Deployment" for kind, _ in render())
    objs = render("--set", "loadgen.enabled=true")
    loadgen = objs[("Deployment", "loopserve-loadgen")]["spec"]["template"]["spec"]["containers"][0]
    lenv = {e["name"]: e["value"] for e in loadgen["env"]}
    assert lenv["TARGET"] == "http://traefik.traefik.svc.cluster.local"
    assert lenv["HOST"] == "loopserve.localhost"  # the weighted host, so the canary gets its share
    questions = objs[("ConfigMap", "loopserve-loadgen")]["data"]["questions"].splitlines()
    assert "How many students are there?" in questions
    # Regression: with only runAsNonRoot, the kubelet refused to start curl's named (non-numeric) user.
    sc = loadgen["securityContext"]
    assert sc["runAsNonRoot"] is True and isinstance(sc["runAsUser"], int) and sc["runAsUser"] > 0


def test_grafana_dashboard_configmap_carries_the_generated_json():
    cm = render()[("ConfigMap", "loopserve-grafana-dashboard")]
    assert cm["metadata"]["labels"]["grafana_dashboard"] == "1"
    shipped = json.loads(cm["data"]["loopserve.json"])
    assert shipped == json.loads((CHART / "dashboards" / "loopserve.json").read_text())


def test_environment_adapter_is_served_with_its_checksum():
    """Whatever deploy/env/local names, it renders: a non-base adapter must carry a valid sha256."""
    adapter = yaml.safe_load(ENV_LOCAL.read_text())["adapter"]
    objs = render()
    if adapter["version"] != "base":
        assert re.fullmatch(r"[0-9a-f]{64}", adapter["sha256"])
        fenv = {e["name"]: e["value"] for e in pod_spec(objs)["initContainers"][0]["env"]}
        assert fenv["ADAPTER_SHA256"] == adapter["sha256"]


# ---- Vault -------------------------------------------------------------------------------------


def test_pods_run_as_their_own_service_account():
    objs = render()
    assert pod_spec(objs)["serviceAccountName"] == "loopserve"
    assert ("ServiceAccount", "loopserve") in objs


def test_vault_injector_is_off_unless_enabled():
    annotations = rollout(render("--set", "vault.enabled=false"))["spec"]["template"]["metadata"]["annotations"]
    assert not any(k.startswith("vault.hashicorp.com/") for k in annotations)


def test_vault_injector_writes_the_artifact_token_before_the_download():
    a = rollout(render("--set", "vault.enabled=true"))["spec"]["template"]["metadata"]["annotations"]
    assert a["vault.hashicorp.com/agent-inject"] == "true"
    assert a["vault.hashicorp.com/role"] == "loopserve"
    assert a["vault.hashicorp.com/agent-init-first"] == "true"  # before fetch-model
    assert a["vault.hashicorp.com/agent-pre-populate-only"] == "true"  # no sidecar left running
    path = a["vault.hashicorp.com/agent-inject-secret-artifacts-token"]
    assert path == "secret/data/loopserve/artifacts"
    assert f'secret "{path}"' in a["vault.hashicorp.com/agent-inject-template-artifacts-token"]
    # the policy the role is bound to reads exactly this path
    assert f'path "{path}"' in (REPO / "infra" / "vault" / "policies" / "loopserve-pod.hcl").read_text()


def test_fetch_sends_the_vault_token_only_when_it_has_one():
    script = pod_spec(render())["initContainers"][0]["args"][0]
    assert "if [ -s /vault/secrets/artifacts-token ]" in script
    assert "Authorization: Bearer" in script and '-H "@$4"' in script


def test_environment_turns_vault_on():
    assert yaml.safe_load(ENV_LOCAL.read_text())["vault"]["enabled"] is True
