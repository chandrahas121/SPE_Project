# LoopServe

LoopServe is a text-to-SQL service with an MLOps delivery loop around it. You ask a
question in English about a university database. A small LLM (Qwen2.5-Coder-0.5B,
served by llama.cpp) writes the SQL. LoopServe checks the SQL, runs it read-only, and
returns the rows.

Every change, whether to the code or to the model (a LoRA adapter), is designed to go through the same path:

```
Jenkins → Docker Hub → GitOps (Argo CD) → canary (Argo Rollouts) → automatic rollback
```

Kibana and Grafana show each request labelled with the version that served it.

**Design, plan and low-level design:** [docs/DESIGN.md](docs/DESIGN.md)

## Status

| Area | State |
|---|---|
| API, SQL safety, UI, dataset, evaluation harness | ✅ done |
| Docker image (tests run inside the build) + Compose stack | ✅ done |
| Training pipeline (rejection sampling + LoRA → gate → GGUF), laptop GPU; real + degraded adapters trained | ✅ done |
| CI/CD: Jenkins (JCasC) → Docker Hub → GitOps commit → Argo CD → kind; push to serving in ~2.5 min | ✅ done (Phase 2) |
| Observability: Prometheus/Grafana, ELK with Filebeat and a Kibana dashboard | ✅ done (Phase 2) |
| GitHub webhook via ngrok (only the webhook path is public, signed deliveries) | ✅ live |
| Canary releases (Argo Rollouts): golden-question gate + Prometheus SLOs, automatic rollback; HPA; Grafana dashboard | ✅ done (Phase 3) |
| Tests: 455 unit/fuzz/security/contract/chart/pipeline/dashboard/Ansible + 32 integration, 99% coverage, 95% floor in the image build | ✅ done |
| Ansible: one playbook, 12 tagged roles, provisions the whole platform (idempotent) | ✅ done (Phase 4) |
| Vault: Jenkins' secrets (AppRole) and the pods' artifact token (Agent Injector) | ✅ done (Phase 4) |
| MLflow: lineage of both trained adapters | ✅ done (Phase 4) |
| External benchmarks: Spider dev, BIRD mini-dev (evaluation only; results committed in `benchmarks/results/`) | 📋 planned |

Results on the held-out test set (n=70), measured through the API as served (llama.cpp on CPU):

| Metric | Base model | Fine-tuned (LoRA `a20261128-2043`) |
|---|---|---|
| Execution accuracy | 62.9% | **97.1%** |
| Question types never seen in training (n=21) | 57.1% | **100%** |
| Invalid SQL | 15.7% | **0%** |
| Unsafe SQL | 0% | 0% |
| p95 latency (CPU) | 591 ms | 597 ms |

The adapter was trained on the laptop GPU in about 7 minutes, using rejection sampling and LoRA. A
deliberately degraded adapter (60% wrong labels) was rejected by the quality gate. It is kept for the
rollback demo. Details are in [docs/DESIGN.md §8](docs/DESIGN.md).

## Quick start

You need Docker (Docker Engine on Ubuntu). A first run downloads the ~530 MB model, checksum-verified.

```bash
docker compose up -d --build        # api on http://localhost:8000, llama-server on :8081
```

Open http://localhost:8000 and try "Which department has the most students?".

## Minimum specs

The full platform runs on one laptop; this is what it was built and measured on.

| | Minimum | Notes |
|---|---|---|
| CPU | 4 cores | The model runs on CPU (llama.cpp, 4 threads per pod) |
| RAM | 16 GB, with ~8 GB free for the stack | Measured: kind cluster with one app pod ~3.2 GB, Elasticsearch + Kibana ~2.0 GB, Jenkins ~0.6 GB, MLflow ~0.45 GB, Vault/ngrok/artifact server ~0.1 GB. Each extra pod during a canary or HPA scale-out adds ~0.9 GB |
| Disk | ~25 GB free | Images, the kind node, Jenkins home, Elasticsearch data |
| OS and tools | Linux with Docker Engine; kind, kubectl, Helm, Ansible | `ansible-playbook site.yml` checks the tools and free RAM first |
| GPU | Only to retrain | Serving doesn't use it; the two trained adapters are reused |

## Platform (CI/CD, Kubernetes, logs, metrics)

The full delivery platform runs on the same laptop: kind with Traefik, Argo CD, Argo Rollouts,
Prometheus and Grafana, plus Jenkins, ELK, Vault and MLflow in Docker Compose. One command brings it
all up: `cd ansible && ansible-playbook site.yml`. Steps, URLs and logins are in
[infra/README.md](infra/README.md). Once it's up:

| What | Where |
|---|---|
| The app, as deployed by Argo CD | http://loopserve.localhost:8088 (`stable.` / `canary.` prefixes reach one version) |
| Argo Rollouts (canary progress) | http://rollouts.localhost:8088 |
| Jenkins | http://localhost:8085 |
| Argo CD | http://argocd.localhost:8088 |
| Grafana / Prometheus | http://grafana.localhost:8088 / http://prometheus.localhost:8088 |
| Kibana ("LoopServe requests" dashboard) | http://localhost:5601 |
| Vault / MLflow | http://127.0.0.1:8200 / http://localhost:5000 |

To see a change go through the pipeline, edit the release note in
`loopserve/static/index.html`, push, and refresh the app page when the Jenkins run is green.
Every release goes through a canary: 20% of traffic, a golden-question check on the new version as
served, then 50% and an SLO check, then 100%. A failed check rolls back automatically (a broken release
was stopped in 42 s, a bad model in 63 s). The fine-tuned adapter now serves production through the
same path.

## Development

```bash
uv venv --python 3.12 --seed .venv && . .venv/bin/activate   # or: python3 -m venv .venv
pip install -r requirements.txt -r requirements-dev.txt
ruff check . && pytest --cov                            # or: docker build --target test .
pytest -m integration                                   # needs `docker compose up -d` (real model)
```

Evaluate the running stack against the held-out test split:

```bash
python -m loopserve.evaluation --split test --target api --out reports/test.json
```

Regenerate the database and dataset. The output is deterministic, and tests check its hashes.

```bash
python -m scripts.build_db && python -m scripts.make_dataset
```

## Training

Training runs in Docker on the laptop GPU. See [train/README.md](train/README.md).

```bash
docker build -f train/Dockerfile -t loopserve-train:gpu .
docker run --rm --gpus all -v loopserve-hf:/cache/huggingface \
  -v ./train/outputs:/workspace/train/outputs loopserve-train:gpu --config train/config.yaml
```

## Repository layout

| Path | Contents |
|---|---|
| `loopserve/` | FastAPI app, SQL guard and read-only executor, llama.cpp client, metrics, JSON logging, evaluation CLI, UI |
| `scripts/`, `data/` | Deterministic database and dataset generation, splits and manifest; pipeline helpers (build guard, tag bump, deploy check, Kibana dashboard generator) |
| `tests/` | pytest suite |
| `train/` | Training pipeline and image |
| `Jenkinsfile` | CI/CD pipeline: guard → test → build → scan → push → GitOps commit → verify |
| `deploy/` | GitOps source of truth: Helm chart, per-environment values (bumped by `loopserve-bot`), Argo CD Application |
| `infra/` | kind config, platform Helm values, Compose stacks (Jenkins, ELK, Vault, MLflow, artifact server), runbook |
| `ansible/` | `site.yml` and the roles that provision the whole platform |
| `docs/` | Design document, project guide, demo runbook (`DEMO.md`), report and contribution statement (`report/`, built to PDF with `docs/report/build.sh`) |

