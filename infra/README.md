# Platform runbook

This folder sets up the platform around LoopServe on one Ubuntu laptop: a kind cluster with
Traefik, Argo CD, Prometheus and Grafana, plus Jenkins and ELK as host Docker Compose stacks. Ansible
roles (Phase 4) will wrap these same steps; until then, run them by hand in this order.

| Folder | Contents |
|---|---|
| `kind/cluster.yaml` | Single-node cluster `loopserve`; node ports 80/443 → `127.0.0.1:8088/8443` |
| `platform/` | Helm values: `traefik-values.yaml`, `argocd-values.yaml`, `monitoring-values.yaml` |
| `jenkins/` | Jenkins image (plugins, JCasC), Compose stack with the ngrok webhook tunnel |
| `elk/` | Elasticsearch + Kibana Compose stack, Filebeat DaemonSet, Kibana dashboard |

## Prerequisites

- Docker Engine, plus `kind` 0.33, `kubectl` 1.37 and `helm` 3.22 in `~/.local/bin`.
- A `.env` file in the repo root (gitignored, `chmod 600`) with:

  | Variable | What |
  |---|---|
  | `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN` | Docker Hub account and access token (Read & Write) |
  | `GITHUB_BOT_USER`, `GITHUB_BOT_TOKEN` | GitHub account with push access and a classic token with `public_repo` |
  | `GITHUB_WEBHOOK_SECRET` | Random string; also entered in the GitHub webhook |
  | `NGROK_AUTHTOKEN`, `NGROK_DOMAIN` | ngrok token and the account's free static domain |
  | `JENKINS_ADMIN_PASSWORD` | Random string for the Jenkins `admin` user |

- About 7 GB of free RAM for everything (check with `free -h`). Close heavy desktop apps first.

## Bring-up (from the repo root)

```bash
# 1. Cluster + ingress
kind create cluster --config infra/kind/cluster.yaml
helm repo add traefik https://traefik.github.io/charts
helm repo add argo https://argoproj.github.io/argo-helm
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install traefik traefik/traefik --version 42.4.3 \
  -n traefik --create-namespace -f infra/platform/traefik-values.yaml --wait

# 2. Monitoring (before Argo CD, so the chart's ServiceMonitor renders on the first sync)
helm upgrade --install monitoring prometheus-community/kube-prometheus-stack --version 94.4.2 \
  -n monitoring --create-namespace -f infra/platform/monitoring-values.yaml --timeout 10m

# 3. Argo CD + the LoopServe Application (deploys whatever deploy/ on main says)
helm upgrade --install argocd argo/argo-cd --version 10.20.2 \
  -n argocd --create-namespace -f infra/platform/argocd-values.yaml --wait
kubectl apply -n argocd -f deploy/argocd/loopserve.yaml

# 4. Jenkins + ngrok (needs the "kind" Docker network from step 1)
DOCKER_GID=$(stat -c %g /var/run/docker.sock) \
  docker compose --env-file .env -f infra/jenkins/docker-compose.yml up -d --build

# 5. ELK, then Filebeat (also needs the "kind" network)
docker compose -f infra/elk/docker-compose.yml up -d
kubectl apply -f infra/elk/filebeat.yaml
```

The first LoopServe pod downloads the 530 MB model into its PVC, which takes about 2 minutes.
Later pods reuse it.

## URLs and logins

| What | URL | Login |
|---|---|---|
| LoopServe | http://loopserve.localhost:8088 | — |
| Jenkins | http://localhost:8085 | `admin` / `JENKINS_ADMIN_PASSWORD` from `.env` |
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

## The pipeline in one picture

```
git push ─webhook─▶ Jenkins: Guard → Test → Build → Scan → Push ─▶ Docker Hub
                                                        │
                    loopserve-bot commits image.tag ◀───┘ (deploy/env/local/values.yaml, [skip ci])
                                │
                    Argo CD (polls every 60 s) ─▶ rolling update in kind ─▶ Jenkins Verify
```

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
docker compose --env-file .env -f infra/jenkins/docker-compose.yml stop

# Back again
docker start loopserve-control-plane
docker compose -f infra/elk/docker-compose.yml start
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
| Argo CD app stays `Progressing` | Check `kubectl -n loopserve get pods`. The first pod waits ~2 min for the model download |
| Pod `ImagePullBackOff` | `image.tag` in `deploy/env/local/values.yaml` isn't on Docker Hub yet; run the pipeline |
| Kibana or Grafana restarting | Out of memory; check `free -h` and close apps. The limits are in the values/Compose files |
| No documents in `loopserve-*` | `kubectl -n logging logs ds/filebeat`; Elasticsearch must be up and on the `kind` network |
| Webhook delivery fails in GitHub | ngrok down (`docker ps \| grep ngrok`), wrong secret (HTTP 400), or a wrong path (HTTP 404 from the policy) |
