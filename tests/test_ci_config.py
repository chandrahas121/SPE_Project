"""Cross-file consistency of the delivery pipeline's configuration.

The pipeline is spread over the Jenkinsfile, Jenkins' JCasC, the Compose stack, the kind config,
the Helm chart and the Argo CD Application. A name that drifts between two of them (a credential id,
the image repository, the kind node name) breaks the pipeline only at run time, in the middle of a
deploy. These tests catch that on every commit.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
JENKINSFILE = (REPO / "Jenkinsfile").read_text()
CASC = yaml.safe_load((REPO / "infra" / "jenkins" / "casc.yaml").read_text())
JENKINS_COMPOSE = yaml.safe_load((REPO / "infra" / "jenkins" / "docker-compose.yml").read_text())
KIND = yaml.safe_load((REPO / "infra" / "kind" / "cluster.yaml").read_text())
CHART_VALUES = yaml.safe_load((REPO / "deploy" / "charts" / "loopserve" / "values.yaml").read_text())
ARGO_APP = yaml.safe_load((REPO / "deploy" / "argocd" / "loopserve.yaml").read_text())


def jenkinsfile_env(name: str) -> str:
    m = re.search(rf"^\s*{name} = '([^']*)'", JENKINSFILE, re.M)
    assert m, f"{name} not set in the Jenkinsfile environment block"
    return m.group(1)


def casc_credentials() -> dict[str, dict]:
    out = {}
    for entry in CASC["credentials"]["system"]["domainCredentials"][0]["credentials"]:
        (body,) = entry.values()
        out[body["id"]] = body
    return out


# ---- all config files ---------------------------------------------------------------------------


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys (plain YAML silently keeps the last one)."""


def _no_duplicates(loader, node, deep=False):
    keys = [loader.construct_object(k, deep=deep) for k, _ in node.value]
    dupes = {k for k in keys if keys.count(k) > 1}
    if dupes:
        raise yaml.constructor.ConstructorError(None, None, f"duplicate keys {sorted(dupes)}", node.start_mark)
    return loader.construct_mapping(node, deep)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)

CONFIG_FILES = sorted(
    p
    for top in ("infra", "deploy", "ansible")
    for p in (REPO / top).rglob("*.y*ml")
    if "templates" not in p.parts  # Helm templates aren't YAML until rendered
) + [REPO / "docker-compose.yml", REPO / "docker-compose.adapter.yml"]


@pytest.mark.parametrize("path", CONFIG_FILES, ids=lambda p: str(p.relative_to(REPO)))
def test_config_files_parse_without_duplicate_keys(path):
    docs = list(yaml.load_all(path.read_text(), Loader=_StrictLoader))
    assert docs and all(d is not None for d in docs)


def test_strict_loader_catches_duplicates():
    with pytest.raises(yaml.constructor.ConstructorError):
        yaml.load("server: {a: 1}\nserver: {b: 2}\n", Loader=_StrictLoader)


# ---- Jenkins ------------------------------------------------------------------------------------


def test_every_credential_the_jenkinsfile_uses_is_defined_in_casc():
    used = set(re.findall(r"credentialsId:\s*'([^']+)'", JENKINSFILE))
    assert used == {"dockerhub", "github-bot"}
    assert used <= casc_credentials().keys()


def test_casc_holds_no_secrets_only_references():
    for cred in casc_credentials().values():
        for key in ("password", "secret"):
            if key in cred:
                assert re.fullmatch(r"\$\{[A-Z_]+\}", cred[key]), f"{cred['id']}.{key} must be an env reference"
    admin = CASC["jenkins"]["securityRealm"]["local"]["users"][0]
    assert admin["password"] == "${JENKINS_ADMIN_PASSWORD}"


def test_casc_secrets_come_from_vault_not_the_container_environment():
    """casc.yaml's ${...} references resolve from Vault (CASC_VAULT_PATHS); compose passes only the
    AppRole login, never a secret itself."""
    lines = (REPO / "infra" / "jenkins" / "casc.yaml").read_text().splitlines()
    code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    referenced = set(re.findall(r"\$\{([A-Z_]+)\}", code))
    seeded = set(
        yaml.safe_load((REPO / "ansible" / "roles" / "vault" / "defaults" / "main.yml").read_text())[
            "vault_jenkins_keys"
        ]
    )
    assert referenced and referenced <= seeded
    env = JENKINS_COMPOSE["services"]["jenkins"]["environment"]
    assert set(env) == {
        "CASC_VAULT_URL",
        "CASC_VAULT_APPROLE",
        "CASC_VAULT_APPROLE_SECRET",
        "CASC_VAULT_PATHS",
        "CASC_VAULT_ENGINE_VERSION",
    }
    assert env["CASC_VAULT_PATHS"] == "secret/loopserve/jenkins"
    assert not referenced & set(env), "a secret is passed in the container environment"


def test_jenkins_is_locked_down():
    assert CASC["jenkins"]["securityRealm"]["local"]["allowsSignup"] is False
    assert CASC["jenkins"]["authorizationStrategy"]["loggedInUsersCanDoAnything"]["allowAnonymousRead"] is False
    hook = CASC["unclassified"]["gitHubPluginConfig"]["hookSecretConfigs"][0]["credentialsId"]
    assert hook in casc_credentials()


def test_jenkins_ui_is_only_published_on_localhost():
    for svc in JENKINS_COMPOSE["services"].values():
        for port in svc.get("ports", []):
            assert port.startswith("127.0.0.1:"), port


def test_ngrok_only_forwards_the_webhook():
    policy = yaml.safe_load((REPO / "infra" / "jenkins" / "ngrok-policy.yml").read_text())
    (rule,) = policy["on_http_request"]
    assert rule["expressions"] == ["!(req.method == 'POST' && req.url.path == '/github-webhook/')"]
    assert rule["actions"][0]["type"] == "custom-response"
    assert "--traffic-policy-file" in JENKINS_COMPOSE["services"]["ngrok"]["command"][0]


def test_job_builds_this_repo_from_the_jenkinsfile():
    script = CASC["jobs"][0]["script"]
    assert "scriptPath('Jenkinsfile')" in script
    assert "credentials('github-bot')" in script
    assert "githubPush()" in script and "githubPush()" in JENKINSFILE
    assert re.search(r"branch\('\*/main'\)", script)


def _plugins() -> dict[str, str]:
    lines = (REPO / "infra" / "jenkins" / "plugins.txt").read_text().splitlines()
    entries = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    return dict(entry.split(":", 1) for entry in entries)


def test_job_parameters_match_the_jenkinsfile():
    # JCasC re-creates the job on each start; without the parameter there, buildWithParameters
    # returns 400 until the Jenkinsfile has run once and re-added it.
    in_jenkinsfile = set(re.findall(r"booleanParam\(name: '([A-Z_]+)'", JENKINSFILE))
    in_casc = set(re.findall(r"booleanParam\('([A-Z_]+)'", CASC["jobs"][0]["script"]))
    assert in_jenkinsfile == in_casc == {"FORCE_BUILD"}


def test_required_plugins_are_installed():
    plugins = _plugins()
    assert {"configuration-as-code", "job-dsl", "workflow-aggregator", "git", "github"} <= plugins.keys()
    assert {"credentials-binding", "timestamper"} <= plugins.keys()  # withCredentials, timestamps()


def test_every_plugin_version_is_pinned():
    assert all(version and version != "latest" for version in _plugins().values())


# ---- Jenkinsfile <-> deploy/ <-> kind -------------------------------------------------------------


def test_jenkins_pushes_the_image_the_chart_deploys():
    assert jenkinsfile_env("IMAGE") == CHART_VALUES["image"]["repository"]


def test_jenkins_bumps_the_file_argo_cd_reads():
    values_file = jenkinsfile_env("VALUES_FILE")
    assert (REPO / values_file).is_file()
    (value_file,) = ARGO_APP["spec"]["source"]["helm"]["valueFiles"]
    # Argo CD resolves value files relative to the chart path.
    resolved = os.path.normpath(os.path.join(ARGO_APP["spec"]["source"]["path"], value_file))
    assert Path(resolved).as_posix() == values_file


def test_bot_commits_are_skipped_by_the_guard():
    from scripts.ci_guard import BOT_AUTHOR, decide

    assert f"git config user.name {BOT_AUTHOR}" in JENKINSFILE
    assert "[skip ci]" in JENKINSFILE
    assert decide(BOT_AUTHOR, "deploy: api abc [skip ci]", [jenkinsfile_env("VALUES_FILE")])[0] is False


def test_verify_stage_reaches_the_kind_ingress():
    assert jenkinsfile_env("APP_URL") == f"http://{KIND['name']}-control-plane"
    # The stable host, not the weighted one: during a canary the weighted host answers with the new
    # version for a share of requests, which would let Verify pass before the canary is promoted.
    assert jenkinsfile_env("APP_HOST") == CHART_VALUES["ingress"]["stableHost"]
    assert jenkinsfile_env("APP_HOST") != CHART_VALUES["ingress"]["host"]
    assert "kind" in JENKINS_COMPOSE["services"]["jenkins"]["networks"]
    assert JENKINS_COMPOSE["networks"]["kind"]["external"] is True


def test_kind_publishes_the_ingress_on_localhost_only():
    (node,) = KIND["nodes"]
    assert node["labels"]["ingress-ready"] == "true"
    mappings = {m["containerPort"]: m for m in node["extraPortMappings"]}
    assert mappings[80]["hostPort"] == 8088 and mappings[443]["hostPort"] == 8443
    assert all(m["listenAddress"] == "127.0.0.1" for m in mappings.values())


@pytest.mark.parametrize("image", ["TRIVY_IMAGE"])
def test_pipeline_tool_images_are_pinned(image):
    assert re.fullmatch(r"[\w./-]+:\d+\.\d+\.\d+", jenkinsfile_env(image))


# ---- Argo CD ------------------------------------------------------------------------------------


def test_argo_cd_watches_only_deploy_on_main():
    src = ARGO_APP["spec"]["source"]
    assert src["repoURL"] == "https://github.com/chandrahas121/SPE_Project.git"
    assert src["targetRevision"] == "main"
    assert src["path"].startswith("deploy/")
    assert (REPO / src["path"] / "Chart.yaml").is_file()


def test_argo_cd_self_heals_and_prunes():
    policy = ARGO_APP["spec"]["syncPolicy"]
    assert policy["automated"] == {"prune": True, "selfHeal": True}
    assert "CreateNamespace=true" in policy["syncOptions"]
    assert ARGO_APP["spec"]["destination"]["namespace"] == "loopserve"
