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
    local_only = {"adapters"}  # gitignored model files; preflight only warns when they're missing
    for rel in re.findall(r"\{\{ repo_root \}\}/([\w./-]+)", text):
        if rel not in local_only:
            assert (REPO / rel).exists(), rel


def test_preflight_requires_every_secret_jenkins_compose_needs():
    compose = (REPO / "infra" / "jenkins" / "docker-compose.yml").read_text()
    required_by_compose = set(re.findall(r"\$\{([A-Z_]+):\?", compose))
    assert required_by_compose <= set(GROUP_VARS["required_env_keys"])


def test_modules_come_from_builtin_or_pinned_collections():
    pinned = {c["name"] for c in yaml.safe_load((ANSIBLE / "requirements.yml").read_text())["collections"]}
    assert all(
        re.fullmatch(r"\d+\.\d+\.\d+", str(c["version"]))
        for c in yaml.safe_load((ANSIBLE / "requirements.yml").read_text())["collections"]
    )
    task_keys = {"name", "vars", "register", "when", "loop", "changed_when", "failed_when", "retries"}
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
