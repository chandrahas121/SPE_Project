"""Ansible provisioning (ansible/): structure and consistency with the rest of the repo.

The playbook wraps the manual steps in infra/README.md and reads the same values files, Compose
files and Argo CD Application. A chart version or path that drifts between the playbook and those
files would only show up when someone rebuilds the platform, so it is checked here on every commit.
`ansible-playbook --syntax-check` also runs when Ansible is installed (it isn't in the CI image).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ANSIBLE = REPO / "ansible"
SITE = yaml.safe_load((ANSIBLE / "site.yml").read_text())
GROUP_VARS = yaml.safe_load((ANSIBLE / "group_vars" / "all.yml").read_text())
RUNBOOK = (REPO / "infra" / "README.md").read_text()
ROLES = [r["role"] for r in SITE[0]["roles"]]


def role_tasks(role: str) -> list[dict]:
    return yaml.safe_load((ANSIBLE / "roles" / role / "tasks" / "main.yml").read_text())


def all_tasks() -> list[tuple[str, dict]]:
    roles = sorted(p.name for p in (ANSIBLE / "roles").iterdir() if p.is_dir())
    return [(role, task) for role in roles for task in role_tasks(role)]


def test_every_role_exists_and_has_tasks():
    for role in [*ROLES, "helm_release"]:
        assert (ANSIBLE / "roles" / role / "tasks" / "main.yml").is_file(), role


def test_every_layer_has_its_own_tag_and_preflight_always_runs():
    tags = {r["role"]: r["tags"] for r in SITE[0]["roles"]}
    assert tags["preflight"] == ["always"]
    layer_tags = [t for role, ts in tags.items() if role != "preflight" for t in ts]
    assert len(layer_tags) == len(set(layer_tags)), "two roles share a tag; --tags would run both"


def test_layers_run_in_dependency_order():
    order = {role: i for i, role in enumerate(ROLES)}
    assert order["preflight"] == 0 and order["kind_cluster"] == 1
    assert order["monitoring"] < order["argocd"]  # the app's ServiceMonitor needs the CRDs on first sync
    assert order["artifacts"] < order["argocd"]  # adapter downloads at the first rollout
    assert order["kind_cluster"] < order["jenkins"] and order["kind_cluster"] < order["elk"]  # "kind" network


def test_helm_releases_match_the_runbook_and_values_files_exist():
    for name, rel in GROUP_VARS["helm_releases"].items():
        assert (REPO / rel["values_file"]).is_file(), rel["values_file"]
        assert rel["chart"].split("/")[0] in GROUP_VARS["helm_repos"]
        # infra/README.md documents the same release, chart and version
        pattern = rf"helm upgrade --install {re.escape(name)} \S*{re.escape(rel['chart'].split('/')[1])}"
        pattern += rf"\s+--version {re.escape(str(rel['version']))}"
        assert re.search(pattern, RUNBOOK.replace("\\\n", " ")), f"{name} {rel['version']} not in infra/README.md"


def test_every_helm_release_is_installed_by_a_role():
    used = set()
    for _, task in all_tasks():
        include = task.get("ansible.builtin.include_role")
        if include and include.get("name") == "helm_release":
            used.add(task["vars"]["release"])
    assert used == set(GROUP_VARS["helm_releases"])


def test_paths_the_roles_use_exist():
    text = "\n".join((p.read_text()) for p in (ANSIBLE / "roles").glob("*/tasks/main.yml"))
    # gitignored local data: model files (preflight only warns) and Vault's keys (created at init)
    local_only = {"adapters", "train/outputs"}  # mlflow only logs runs that exist
    for rel in re.findall(r"\{\{ repo_root \}\}/([\w./-]+)", text):
        if rel not in local_only and not rel.startswith(".vault"):
            assert (REPO / rel).exists(), rel


VAULT_DEFAULTS = yaml.safe_load((ANSIBLE / "roles" / "vault" / "defaults" / "main.yml").read_text())


def test_jenkins_starts_with_only_its_vault_login_from_env():
    """Jenkins' container needs only the AppRole login, which the vault role writes to .env. The
    secrets themselves are seeded into Vault from .env, so preflight still requires them."""
    jenkins_env = yaml.safe_load((REPO / "infra" / "jenkins" / "docker-compose.yml").read_text())["services"][
        "jenkins"
    ]["environment"]
    required = {m for v in jenkins_env.values() for m in re.findall(r"\$\{([A-Z_]+):\?", str(v))}
    assert required == {"VAULT_JENKINS_ROLE_ID", "VAULT_JENKINS_SECRET_ID"}
    assert set(VAULT_DEFAULTS["vault_jenkins_keys"]) <= set(GROUP_VARS["required_env_keys"])


def test_vault_comes_before_everything_that_reads_from_it():
    order = {role: i for i, role in enumerate(ROLES)}
    assert order["kind_cluster"] < order["vault"]  # Kubernetes auth needs the API server
    for consumer in ("artifacts", "argocd", "jenkins"):
        assert order["vault"] < order[consumer], consumer


# Results or arguments that hold secrets: Vault's keys and root token, .env, issued credentials,
# secret data read back from Vault, and generated tokens.
SENSITIVE = (
    "ansible.builtin.slurp",
    "vault_init",
    "vault_keys",
    "jenkins_seed",
    "jenkins_secret_id",
    "reviewer_secret",
    "/v1/secret/data/",
    "ansible.builtin.password",
)


@pytest.mark.parametrize("role", ["preflight", "vault", "artifacts"])
def test_tasks_that_touch_secrets_never_log_them(role):
    for task in role_tasks(role):
        text = yaml.safe_dump({k: v for k, v in task.items() if k != "when"})
        if any(re.search(rf"(?<![\w]){re.escape(marker)}(?![\w])", text) for marker in SENSITIVE):
            assert task.get("no_log") is True, f"{role}: '{task['name']}' handles a secret without no_log"


def test_vault_policies_grant_read_on_their_own_path_only():
    policies = REPO / "infra" / "vault" / "policies"
    expected = {"jenkins": "secret/data/loopserve/jenkins", "loopserve-pod": "secret/data/loopserve/artifacts"}
    assert set(VAULT_DEFAULTS["vault_policies"]) == set(expected)
    for name, path in expected.items():
        text = (policies / f"{name}.hcl").read_text()
        assert re.findall(r'path "([^"]+)"', text) == [path]
        assert re.findall(r"capabilities = \[([^\]]*)\]", text) == ['"read"']


def test_vault_keeps_its_keys_out_of_git():
    gitignore = (REPO / ".gitignore").read_text().splitlines()
    assert ".vault/" in gitignore and ".env" in gitignore
    assert ".vault/" in (REPO / ".dockerignore").read_text().splitlines()
    assert VAULT_DEFAULTS["vault_keys_file"].endswith(".vault/init.json")


def test_modules_come_from_builtin_or_pinned_collections():
    pinned = {c["name"] for c in yaml.safe_load((ANSIBLE / "requirements.yml").read_text())["collections"]}
    assert all(
        re.fullmatch(r"\d+\.\d+\.\d+", str(c["version"]))
        for c in yaml.safe_load((ANSIBLE / "requirements.yml").read_text())["collections"]
    )
    task_keys = {"name", "vars", "register", "when", "loop", "loop_control", "changed_when", "failed_when"}
    task_keys |= {"retries"}
    task_keys |= {"delay", "until", "environment", "no_log", "tags"}
    for role, task in all_tasks():
        (module,) = [k for k in task if k not in task_keys]
        namespace = ".".join(module.split(".")[:2])
        assert namespace == "ansible.builtin" or namespace in pinned, f"{role}: {module}"


def test_tasks_that_shell_out_report_changes_honestly():
    """A command task without changed_when always reports 'changed', so a rerun never looks idempotent."""
    for role, task in all_tasks():
        if "ansible.builtin.command" in task:
            assert "changed_when" in task, f"{role}: {task['name']}"


def test_secrets_are_not_printed():
    (read_env,) = [t for t in role_tasks("preflight") if t["name"] == "Read .env"]
    assert read_env["no_log"] is True


@pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible is not installed")
def test_playbook_syntax_check():
    res = subprocess.run(
        ["ansible-playbook", "site.yml", "--syntax-check"], cwd=ANSIBLE, capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr


# ---- MLflow --------------------------------------------------------------------------------------

MLFLOW_COMPOSE = yaml.safe_load((REPO / "infra" / "mlflow" / "docker-compose.yml").read_text())


def test_mlflow_server_stays_within_the_laptops_memory():
    """MLflow 3's background job runner took the server to 1.85 GB; it is off and the limit holds."""
    server = MLFLOW_COMPOSE["services"]["mlflow"]
    assert server["environment"]["MLFLOW_SERVER_ENABLE_JOB_EXECUTION"] == "false"
    assert "--workers=1" in server["command"]
    assert server["mem_limit"] == "768m"
    assert all(p.startswith("127.0.0.1:") for p in server["ports"])


def test_mlflow_matches_the_training_image_version():
    pinned = re.search(r"^mlflow==(\S+)$", (REPO / "train" / "requirements.txt").read_text(), re.M).group(1)
    assert MLFLOW_COMPOSE["services"]["mlflow"]["image"] == f"ghcr.io/mlflow/mlflow:v{pinned}"


def test_logging_existing_runs_is_idempotent():
    job = MLFLOW_COMPOSE["services"]["log-runs"]
    assert "--skip-existing" in job["command"][0]
    assert job["profiles"] == ["tools"]  # never started by a plain `up`
    assert "../../train:/app/train:ro" in job["volumes"]
    (log_task,) = [t for t in role_tasks("mlflow") if "ansible.builtin.command" in t]
    assert log_task["changed_when"] == "'logged as mlflow run' in log_runs.stdout"


def test_stale_pod_tokens_are_replaced():
    # On 2026-12-15 the laptop booted with its clock 5.5 h fast and NTP set it back: the pods'
    # service-account tokens were "not yet valid", the API server answered "Unauthorized", and CoreDNS
    # and the controllers crash-looped. The playbook detects that and recreates the pods.
    kind = {t["name"]: t for t in role_tasks("kind_cluster")}
    check = kind["Check that CoreDNS can talk to the API server"]
    assert check["failed_when"] is False  # a failure is the signal, not an error
    assert kind["Remember whether the pods need fresh tokens"]["ansible.builtin.set_fact"] == {
        "kind_stale_pods": "{{ coredns_ready.rc != 0 }}"
    }
    recreate = kind["Recreate pods so they get fresh service-account tokens"]
    assert recreate["when"] == "kind_stale_pods"
    assert "delete pods --all" in recreate["ansible.builtin.command"]
    assert "difference(['loopserve'])" in recreate["loop"]  # those need Vault's injector first
    # LoopServe's pods are recreated once Vault and the artifact server are back.
    argocd = {t["name"]: t for t in role_tasks("argocd")}
    app = argocd["Recreate the LoopServe pods when their tokens are stale"]
    assert "--namespace loopserve" in app["ansible.builtin.command"]
    assert app["when"] == "kind_stale_pods | default(false)"
    order = {role: i for i, role in enumerate(ROLES)}
    assert order["vault"] < order["argocd"] and order["artifacts"] < order["argocd"]
