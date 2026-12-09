# Platform runbook

This folder sets up the platform around LoopServe on one Ubuntu laptop: a kind cluster with
Traefik, Argo CD, Prometheus and Grafana, plus Jenkins and ELK as host Docker Compose stacks. Ansible
roles (Phase 4) will wrap these same steps; until then, run them by hand in this order.

| Folder | Contents |
|---|---|
| `kind/cluster.yaml` | Single-node cluster `loopserve`; node ports 80/443 → `127.0.0.1:8088/8443` |
| `platform/` | Helm values: Traefik, Argo CD, Prometheus/Grafana, Argo Rollouts, metrics-server |
| `jenkins/` | Jenkins image (plugins, JCasC), Compose stack with the ngrok webhook tunnel |
| `elk/` | Elasticsearch + Kibana Compose stack, Filebeat DaemonSet, Kibana dashboard |
| `artifacts/` | Read-only nginx that serves `./adapters` to the cluster; downloads need a token from Vault |
| `vault/` | Vault server (Compose), its policies, and the account Vault uses to check pod tokens |
| `mlflow/` | MLflow tracking server (Compose) and a one-shot job that logs `train/outputs/*` |

## Prerequisites

- Docker Engine, plus `kind` 0.33, `kubectl` 1.37, `helm` 3.22 and the `kubectl-argo-rollouts` 1.10.2
  plugin in `~/.local/bin`.
- The trained adapters in `./adapters/<version>/adapter.gguf` (gitignored; copied from `train/outputs/`).
- A `.env` file in the repo root (gitignored, `chmod 600`) with:

  | Variable | What |
  |---|---|
  | `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN` | Docker Hub account and access token (Read & Write) |
  | `GITHUB_BOT_USER`, `GITHUB_BOT_TOKEN` | GitHub account with push access and a classic token with `public_repo` |
  | `GITHUB_WEBHOOK_SECRET` | Random string; also entered in the GitHub webhook |
  | `NGROK_AUTHTOKEN`, `NGROK_DOMAIN` | ngrok token and the account's free static domain |
  | `JENKINS_ADMIN_PASSWORD` | Random string for the Jenkins `admin` user |

- About 7 GB of free RAM for everything (check with `free -h`). Close heavy desktop apps first: with
  VS Code, ChatGPT and Chrome open the laptop once ran out of memory and thrashed for an hour.
  `docker compose -f infra/elk/docker-compose.yml stop` frees ~2.4 GB if you need it.

## Bring-up with Ansible (one command)

`ansible/site.yml` runs every step below in order, with one role per layer. It's idempotent: on a
running platform it reports `changed=0`.

```bash
cd ansible
ansible-galaxy collection install -r requirements.yml   # once: kubernetes.core, community.docker
ansible-playbook site.yml                                # everything
ansible-playbook site.yml --tags elk                     # one layer: cluster, ingress, monitoring,
                                                         # rollouts, hpa, artifacts, argocd, jenkins, elk
```

`preflight` runs first every time. It checks the tools, the secrets in `.env`, the adapters and free RAM.
The `vault` role runs right after the cluster, because Jenkins and the artifact server read their secrets from it.
The manual steps below do the same thing by hand.

## Bring-up by hand (from the repo root)

```bash
# 1. Cluster + ingress
kind create cluster --config infra/kind/cluster.yaml
helm repo add traefik https://traefik.github.io/charts
helm repo add argo https://argoproj.github.io/argo-helm
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/
helm repo update
helm upgrade --install traefik traefik/traefik --version 42.4.3 \
  -n traefik --create-namespace -f infra/platform/traefik-values.yaml --wait

# 2. Monitoring (before Argo CD, so the chart's ServiceMonitor renders on the first sync)
helm upgrade --install monitoring prometheus-community/kube-prometheus-stack --version 94.4.2 \
  -n monitoring --create-namespace -f infra/platform/monitoring-values.yaml --timeout 10m

# 2b. Vault: the server on the host, then init/unseal/configure (only the Ansible role does that part),
#     and the Agent Injector in kind
docker compose -f infra/vault/docker-compose.yml up -d
(cd ansible && ansible-playbook site.yml --tags vault)   # also installs the injector:
helm upgrade --install vault hashicorp/vault --version 0.35.0 \
  -n vault --create-namespace -f infra/platform/vault-injector-values.yaml --wait

# 3. Canary controller + pod metrics for the HPA, and the adapter file server
helm upgrade --install argo-rollouts argo/argo-rollouts --version 2.43.12 \
  -n argo-rollouts --create-namespace -f infra/platform/argo-rollouts-values.yaml --wait
helm upgrade --install metrics-server metrics-server/metrics-server --version 3.14.0 \
  -n kube-system -f infra/platform/metrics-server-values.yaml --wait
ARTIFACTS_TOKEN=<from Vault: secret/loopserve/artifacts> docker compose -f infra/artifacts/docker-compose.yml up -d

# 4. Argo CD + the LoopServe Application (deploys whatever deploy/ on main says)
helm upgrade --install argocd argo/argo-cd --version 10.20.2 \
  -n argocd --create-namespace -f infra/platform/argocd-values.yaml --wait
kubectl apply -n argocd -f deploy/argocd/loopserve.yaml

# 5. Jenkins + ngrok (needs the "kind" Docker network from step 1)
DOCKER_GID=$(stat -c %g /var/run/docker.sock) \
  docker compose --env-file .env -f infra/jenkins/docker-compose.yml up -d --build

# 5b. MLflow, then log the finished training runs (skips runs already logged)
docker compose -f infra/mlflow/docker-compose.yml up -d mlflow
docker compose -f infra/mlflow/docker-compose.yml --profile tools run --rm log-runs

# 6. ELK, then Filebeat (also needs the "kind" network)
docker compose -f infra/elk/docker-compose.yml up -d
kubectl apply -f infra/elk/filebeat.yaml
```

The first LoopServe pod downloads the 530 MB model into its PVC, which takes about 2 minutes.
Later pods reuse it.

## URLs and logins

| What | URL | Login |
|---|---|---|
| LoopServe (split stable/canary by weight) | http://loopserve.localhost:8088 | — |
| Stable side only / canary side only | http://stable.loopserve.localhost:8088 / http://canary.loopserve.localhost:8088 | — |
| Argo Rollouts dashboard | http://rollouts.localhost:8088 | — (read-only) |
| Jenkins | http://localhost:8085 | `admin` / `JENKINS_ADMIN_PASSWORD` (in Vault, seeded from `.env`) |
| Vault | http://127.0.0.1:8200/ui | root token in `.vault/init.json` (gitignored, owner-only) |
| MLflow | http://localhost:5000 (experiment `loopserve-text2sql`) | — |
| Argo CD | http://argocd.localhost:8088 | `admin` / `kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' \| base64 -d` |
| Grafana | http://grafana.localhost:8088 | `admin` / `kubectl -n monitoring get secret monitoring-grafana -o jsonpath='{.data.admin-password}' \| base64 -d` |
| Prometheus | http://prometheus.localhost:8088 | — |
| Kibana | http://localhost:5601 → Dashboards → "LoopServe requests" | — |
| Webhook (public) | `https://$NGROK_DOMAIN/github-webhook/` | HMAC secret `GITHUB_WEBHOOK_SECRET` |

`*.localhost` resolves to 127.0.0.1 in browsers. If `curl` doesn't resolve it, add
`-H 'Host: loopserve.localhost' http://127.0.0.1:8088/`.

## GitHub webhook (one time, repo owner)

In the repo's **Settings → Webhooks → Add webhook**:
- **Payload URL:** `https://<NGROK_DOMAIN>/github-webhook/`
- **Content type:** `application/json`
- **Secret:** the value of `GITHUB_WEBHOOK_SECRET`
- **Events:** just the push event

Until the webhook exists, start builds from Jenkins (**loopserve → Build with Parameters**).

## Secrets (Vault)

| Path | Holds | Read by | Auth |
|---|---|---|---|
| `secret/loopserve/jenkins` | Docker Hub token, GitHub bot token, webhook secret, admin password | Jenkins at start (JCasC Vault plugin) | AppRole `jenkins`; its role_id/secret_id are the only secrets in Jenkins' environment (`VAULT_JENKINS_*` in `.env`) |
| `secret/loopserve/artifacts` | bearer token for the adapter server | LoopServe pods, via the Agent Injector's init container | Kubernetes auth, service account `loopserve` in namespace `loopserve` |

Each policy grants read on its own path only (`infra/vault/policies/`). The first run of the vault
role seeds Jenkins' secrets from `.env`; after that Vault is the source of truth. To change a secret,
write it in Vault (UI or `vault kv put`) and restart Jenkins.

**After a laptop restart** Vault comes back *sealed*, and Jenkins can't start until it's unsealed:

```bash
cd ansible && ansible-playbook site.yml --tags vault,jenkins,artifacts
```

## The pipeline in one picture

```
git push ─webhook─▶ Jenkins: Guard → Test → Build → Scan → Push ─▶ Docker Hub
                                                        │
                    loopserve-bot commits image.tag ◀───┘ (deploy/env/local/values.yaml, [skip ci])
                                │
                    Argo CD (polls every 60 s) ─▶ Argo Rollouts canary in kind:
                      20% ─▶ golden-question Job ─▶ 50% ─▶ 60 s ─▶ Prometheus SLOs ─▶ 100%
                      (any failure: abort, all traffic back to stable)
                                │
                    Jenkins Verify: stable.loopserve.localhost reports the new version
```

## Canary releases

A model change goes through the same path as code: set `adapter.version` and `adapter.sha256`
(from `train/outputs/<version>/metadata.json`) in `deploy/env/local/values.yaml` and commit.

```bash
kubectl argo rollouts get rollout loopserve -n loopserve --watch   # steps, weights, analysis runs
kubectl -n loopserve get analysisrun                                # Successful / Failed per run
kubectl -n loopserve logs job/<analysisrun-job>                     # the golden Job's report
kubectl argo rollouts abort loopserve -n loopserve                  # stop a canary by hand
kubectl argo rollouts promote loopserve -n loopserve                # skip the remaining steps
```

| Gate | Where | Fails when |
|---|---|---|
| Golden questions | Job at 20%, the release image running `loopserve.evaluation` against `loopserve-canary` | accuracy < 0.6, any model error, invalid > 20%, or any answer not from the canary's revision |
| SLOs | Prometheus at 50%, on the canary's `revision` label | model_error ratio > 5% or p95 ≥ 5 s, twice |

Demos (each ends with stable unchanged; revert the commit afterwards):

| Demo | Change in `deploy/env/local/values.yaml` | Measured outcome |
|---|---|---|
| Bad release | `app: {faultErrorRate: "0.5"}` | golden: 57% model errors → aborted in ~42 s |
| Bad model | adapter `a20261128-2051-degraded`, sha256 `9f6628b2…3dca06` | golden 0.533 < 0.6 → aborted in ~63 s |
| Good model | adapter `a20261128-2043`, sha256 `04871c2d…6dc883` | golden 0.967, SLOs pass → promoted in ~4.5 min |

For traffic during a demo (the HPA and the canary's SLO step use it), add `loadgen: {enabled: true}`.

## Day-to-day

```bash
kubectl -n argocd get application loopserve          # Synced / Healthy?
kubectl -n loopserve get pods
docker logs -f loopserve-jenkins                    # Jenkins server log
docker logs loopserve-ngrok | grep url=             # public tunnel URL
curl -s localhost:9200/_cat/indices/loopserve-*     # log documents arriving?
python -m scripts.kibana_dashboard                  # after editing the dashboard generator
docker compose -f infra/elk/docker-compose.yml up kibana-setup   # re-import the dashboard
```

## Stopping and starting

```bash
# Free the RAM (state is kept: cluster, Jenkins home, Elasticsearch data)
docker stop loopserve-control-plane
docker compose -f infra/elk/docker-compose.yml stop
docker compose -f infra/artifacts/docker-compose.yml stop
docker compose --env-file .env -f infra/jenkins/docker-compose.yml stop

# Back again
docker start loopserve-control-plane
docker compose -f infra/elk/docker-compose.yml start
docker compose -f infra/artifacts/docker-compose.yml start
DOCKER_GID=$(stat -c %g /var/run/docker.sock) docker compose --env-file .env -f infra/jenkins/docker-compose.yml start

# Remove everything
kind delete cluster --name loopserve
docker compose -f infra/elk/docker-compose.yml down -v
docker compose --env-file .env -f infra/jenkins/docker-compose.yml down -v
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Jenkins build is `NOT_BUILT` | The guard skipped it (bot commit, `[skip ci]` in the subject, or only `deploy/`/`docs/` changed). The build description says which. Re-run with `FORCE_BUILD` |
| Argo CD app stays `Progressing` | A canary is running (`kubectl argo rollouts get rollout loopserve -n loopserve`), or the first pod is downloading the model (~2 min) |
| Rollout `Degraded` / Argo CD app `Degraded` | A canary was aborted; stable still serves. `kubectl -n loopserve get analysisrun` and the golden Job's log say why. The next commit to `deploy/` starts a new canary |
| Golden Job: "still serves revision X" | The canary pod never became ready within 4 minutes (model or adapter download, warm-up). Check the canary pod's `fetch-model` and `llm` logs |
| Pod stuck in `Init` | `fetch-model` log: a sha256 mismatch or the artifact server is down (`docker ps \| grep loopserve-artifacts`). `vault-agent-init` log: Vault sealed or unreachable |
| Jenkins won't start after a restart | Vault is sealed: run the vault role (above). `docker logs loopserve-jenkins` shows the Vault error |
| Adapter download returns 401 | The artifact server's token doesn't match Vault's; rerun `--tags artifacts` |
| Pod `ImagePullBackOff` | `image.tag` in `deploy/env/local/values.yaml` isn't on Docker Hub yet; run the pipeline |
| Kibana or Grafana restarting | Out of memory; check `free -h` and close apps. The limits are in the values/Compose files |
| No documents in `loopserve-*` | `kubectl -n logging logs ds/filebeat`; Elasticsearch must be up and on the `kind` network |
| Webhook delivery fails in GitHub | ngrok down (`docker ps \| grep ngrok`), wrong secret (HTTP 400), or a wrong path (HTTP 404 from the policy) |
