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
- **Testing.** Proper testing is required. Every change ships with tests at the right level
  (docs/DESIGN.md §9), and the Docker `test` stage enforces a coverage floor.
- **Never commit:** secrets, `.env`, PDFs, model weights, `train/outputs/`, `reports/`.

## Status (2026-11-25)

- ✅ **Phase 0–1:**
  - Deterministic DB + dataset, SQL guard and read-only executor, FastAPI API + UI.
  - Metrics and JSON logs, evaluation CLI.
  - Multi-stage Dockerfile, Compose stack (API + llama-server).
  - Training pipeline: rejection sampling + LoRA → gate → GGUF, smoke-tested on CPU and on the GPU.
- ✅ **Phase 1.5 (2026-11-25):**
  - Ubuntu setup: venv via uv, tests and Compose stack verified, GPU in Docker working.
  - Testing pass: 255 default tests (unit, Hypothesis fuzz, red-team, contract, regeneration) + 32
    `-m integration`, at 98.7% coverage with a 95% floor in the Docker `test` stage.
  - The pass found and fixed: the `pragma_*` guard gap, parser `RecursionError` → HTTP 500,
    whitespace-only questions, and adapter versions named in local time instead of UTC.
- **Next:** **Phase 2**. Wait for the user's explicit go, and get the credentials listed at the bottom first.
- ✅ **Adapters trained (2026-11-29):** `a20261128-2043` (served test 0.971, golden 0.967, gate passed)
  and `a20261128-2051-degraded` (served golden 0.533, gate failed, kept for the rollback demo). The files
  are in `train/outputs/` and `adapters/` (gitignored, not yet in MinIO). Results are in DESIGN §8.
- **Baseline** (base model, test n=70): accuracy 0.629, invalid-SQL rate 0.157, p95 998 ms on CPU.

## Commands

```bash
uv venv --python 3.12 --seed .venv                 # once; python3-venv isn't installed (no sudo), uv is in ~/.local/bin
. .venv/bin/activate && pip install -r requirements.txt -r requirements-dev.txt
ruff check . && ruff format --check . && pytest --cov   # or: docker build --target test .
pytest -m integration                             # real model; needs the Compose stack up
HYPOTHESIS_PROFILE=thorough pytest tests/test_fuzz.py   # 3000 examples instead of 150
UPDATE_SNAPSHOTS=1 pytest tests/test_contract.py   # only after a deliberate API change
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
- **External benchmarks** are Spider dev + BIRD mini-dev, used for evaluation only (no training on
  them). The raw data is downloaded with pinned sha256 hashes into a gitignored `benchmarks/data/`
  folder, because of its size and because Jenkins clones the repo on every build. The **results** are
  committed in `benchmarks/results/*.json` and shown in a table in the README and DESIGN §8.
  The training gate checks for no regression of more than 2 points on them. The harness is built in Phase 3. Report scores as "LoopServe EX", with the
  contamination caveat.
- **SLO error status.** Only `model_error` counts as a server error. SQL-level outcomes return HTTP 200.

## Gotchas

- **Host.** Ubuntu 22.04.5 (system Python 3.10). The venv uses Python 3.12 via uv to match the image.
  Docker Desktop is also installed; the `default` context (Docker Engine) is the one we use.
- **GPU.** Driver 595 (CUDA 13.2) with Secure Boot on (MOK enrolled), plus the NVIDIA Container Toolkit.
  `docker run --gpus all` works. The training image is 10.7 GB. Containers write `train/outputs/` as root,
  so fix it with `docker run --rm -v ./train/outputs:/o --entrypoint chown loopserve-train:gpu -R 1000:1000 /o`.

- **Ports.** llama-server is published on host port **8081** (container port 8080).
  `loopserve.evaluation --llm-url` defaults to 8081.
- **Line endings.** `data/**/*.jsonl` and `*.json` must stay LF (`.gitattributes`), because
  `data/manifest.json` hashes their bytes.
- **Changing the schema or templates.** Regenerate the DB and dataset, then commit the data and
  the manifest together. The dataset tests enforce hashes and check for leakage.
- **Training memory.** Training uses `batch_size 2 × grad_accum 8` with `expandable_segments`. Batch 4
  ran out of the 8 GB VRAM on the first real run.
  Don't train while the k8s/ELK stack is up, because RAM is the limit.
- **Adapter versions.** Names use UTC time: `aYYYYMMDD-HHMM[-smoke|-degraded]`.
- **SQLite authorizer.** Reads of CTEs and derived tables arrive with `db=None`; real tables
  arrive with `db="main"`.
- **Gate thresholds.** The values in `train/config.yaml` come from the base-model baseline.
  `tests/test_train_logic.py` enforces that they stay consistent with it, and that `corrupt_fraction` stays 0.
- **Test markers.** By default `pytest` deselects `integration`, `slow` and `e2e` (pyproject `addopts`).
  Pass `-m integration` to run those tests. Unit tests never need a network or a model.
- **Coverage omits** `train/common.py`, `train_lora.py` and `pipeline.py`, because they need torch. Keep logic
  that can be tested without a model in `sample_candidates.py`, `versioning.py` and `mlflow_log.py`.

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
