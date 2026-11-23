# CLAUDE.md: working notes for LoopServe

## Project

LoopServe is a text-to-SQL MLOps platform and the final project for **CSE 816 Software
Production Engineering**. The full plan, high-level design and low-level design are in
[docs/DESIGN.md](docs/DESIGN.md). Update it as phases land, using the status markers ✅ / 🚧 / 📋.

**Grading (30 marks):**

| Marks | Item |
|---|---|
| 20 | Working pipeline: GitHub webhook → Jenkins → tests → Docker Hub → deploy; a browser refresh shows the change; logs in ELK with a Kibana dashboard; Docker Compose; Ansible; Kubernetes |
| 3 | Vault, modular Ansible roles, HPA |
| 2 | Innovation |
| 5 | Domain / MLOps |

**Always protect the 20-mark pipeline before adding ML sophistication.**

**Milestones:**
- Nov 25: Phase 2 (Jenkins, image, Argo CD, kind, Prometheus, ELK).
- Dec 2: Phase 3 (dashboards, canary, rollback, evaluation gate).
- Dec 6: Phase 4 (Vault, Ansible, training pipeline + MLflow).

## Working agreements with the user

- **One machine.** Everything runs on the user's laptop: Ubuntu, RTX 4070 Laptop 8 GB, 15 GB RAM,
  Ryzen 7 7745HX. There is no GPU cluster.
- **GPU use.** Training on the laptop GPU is allowed. Mention a long GPU run before starting it.
- **Phases.** Don't start a new phase until the user explicitly says go.
- **Commits.** Pushing to `origin main` is allowed. Make small, logical conventional commits
  (`feat|fix|build|docs|chore(scope): ...`), with a body that explains why. Never one bulky commit.
- **Never commit:** secrets, `.env`, PDFs, model weights, `train/outputs/`, `reports/`.

## Status (2026-11-23)

- ✅ **Phase 0–1:**
  - Deterministic DB + dataset, SQL guard and read-only executor, FastAPI API + UI.
  - Metrics and JSON logs, evaluation CLI, 78 tests.
  - Multi-stage Dockerfile, Compose stack (API + llama-server).
  - Training pipeline: rejection sampling + LoRA → gate → GGUF, smoke-tested on CPU and on the GPU.
- 📋 **Phase 2** has not started. Wait for the user's go.
- 📋 **Real adapter training** has not been run. Two runs are needed: the real adapter, and
  `--degrade 0.6` for the rollback demo. Each takes ~10–15 min on the GPU; wait for the user's go.
- **Baseline** (base model, test n=70): accuracy 0.629, invalid-SQL rate 0.157, p95 998 ms on CPU.

## Commands

```bash
. .venv/bin/activate && pip install -r requirements.txt -r requirements-dev.txt
ruff check . && pytest --cov                      # or: docker build --target test .
docker compose up -d --build                      # api :8000, llama-server :8081
python -m loopserve.evaluation --split test --target api --out reports/test.json
python -m scripts.build_db && python -m scripts.make_dataset   # deterministic; tests pin hashes
docker build -f train/Dockerfile -t loopserve-train:gpu .
docker run --rm --gpus all -v loopserve-hf:/cache/huggingface \
  -v ./train/outputs:/workspace/train/outputs loopserve-train:gpu --config train/config.yaml [--smoke|--degrade 0.6]
```

## Decisions to keep (details in docs/DESIGN.md §2)

- **Single repo.** Argo CD watches only `deploy/`. Jenkins skips commits by `loopserve-bot`,
  commits with `[skip ci]`, and commits that touch only `deploy/`/`docs/`.
- **llama.cpp is pinned to `b12627`.** The serving image and the GGUF converter in the training
  image must stay on the same build, or adapters may not load.
- **Model artifacts never go in Git.** Base GGUF and adapters live in MinIO (planned) and are
  sha256-verified and Cosign-signed.
- **Version identity.** `app_version`, `adapter_version` and `revision` are carried on every
  metric, log line and response header. `revision` is the Argo Rollouts pod-template hash,
  supplied through the downward API.
- **SLO error status.** Only `model_error` counts as a server error. SQL-level outcomes return HTTP 200.

## Gotchas

- **Ports.** llama-server is published on host port **8081** (container port 8080).
  `loopserve.evaluation --llm-url` defaults to 8081.
- **Line endings.** `data/**/*.jsonl` and `*.json` must stay LF (`.gitattributes`), because
  `data/manifest.json` hashes their bytes.
- **Changing the schema or templates.** Regenerate the DB and dataset, then commit the data and
  the manifest together. The dataset tests enforce hashes and check for leakage.
- **Training memory.** Training uses `batch_size 4 × grad_accum 4` to fit in 8 GB of VRAM.
  Don't train while the k8s/ELK stack is up, because RAM is the limit.
- **Adapter versions.** Names use UTC time: `aYYYYMMDD-HHMM[-smoke|-degraded]`.
- **SQLite authorizer.** Reads of CTEs and derived tables arrive with `db=None`; real tables
  arrive with `db="main"`.
- **Gate thresholds.** The values in `train/config.yaml` come from the base-model baseline.

## Phase 2 plan (only after the user says go)

1. Install the tools: kind, kubectl, helm, ansible, trivy, ngrok.
2. Jenkins in Docker with JCasC on port 8080, using the host Docker socket.
3. `Jenkinsfile`: guard → test → build → Trivy → push to Docker Hub → bot bumps `deploy/env/local/values.yaml` → verify.
4. kind cluster (ports 80/443 mapped) + ingress-nginx.
5. Helm chart `deploy/charts/loopserve` (API + llama-server sidecar) and the Argo CD Application.
6. kube-prometheus-stack + ServiceMonitor.
7. ELK through Docker Compose, a Filebeat DaemonSet and a Kibana dashboard.

**Needed from the user:**
- Docker Hub username + access token.
- ngrok authtoken.
- A GitHub fine-grained PAT with contents:write on `SPE_Project`, for the bot commits.
