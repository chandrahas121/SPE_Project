# LoopServe — Plan, Design and Low-Level Design

LoopServe is a text-to-SQL service with a full delivery loop around it. A user asks
a question in English about a university database. A small LLM writes the SQL. The
service checks that the SQL is safe, runs it read-only, and returns the rows.

Around that service sits a DevOps pipeline:

```
commit → Jenkins → tests → image → GitOps → canary → automatic rollback
```

The same pipeline also ships **model updates** (LoRA adapters), not only code updates.
Every request is observable by version in Kibana and Grafana.

> Status legend: ✅ built and verified · 🚧 in progress · 📋 planned

---

## 1. Goals and scope

| Goal | How LoopServe meets it |
|---|---|
| A real workload worth operating | An LLM inference service with measurable quality (execution accuracy), latency, and safety outcomes |
| Push-to-production in one loop | A GitHub webhook triggers Jenkins: test → build → scan → push → bump the image tag in `deploy/` → Argo CD sync → canary |
| Unsafe releases never reach all users | Argo Rollouts canary gated by Prometheus SLOs **and** a golden-question accuracy Job, with automatic rollback |
| Model updates ship like code | Training → offline gate → adapter on the token-protected artifact server (sha256 pinned) → deploy-commit → the same canary |
| Everything reproducible | Pinned images and dependencies, a deterministic dataset with hashes, JCasC for Jenkins, Ansible for the platform |

**Out of scope:**
- Multi-node production clusters.
- GPU inference. Serving is CPU llama.cpp; the laptop GPU is used only for training.
- Arbitrary user databases. The schema is fixed and versioned.

### 1.1 Grading map (CSE 816 capstone rubric, 25 marks)

From `SPE_Capstone_Project.docx` §8. The rubric is tool-agnostic: each stage must be present, automated and sound,
and **the pipeline must genuinely run during the viva** (recordings alone don't earn the deployment and
observability marks).

| Criterion | Marks | LoopServe evidence | Status |
|---|---|---|---|
| Proposal & architecture design | 3 | This document (HLD §3, LLD §5–6); report with architecture diagram (`docs/report/`) | ✅ |
| Version control & team collaboration | 2 | GitHub, conventional commits; both members commit under their own accounts (app/ML vs platform) | ✅ |
| CI/CD pipeline (automated build/test/deploy) | 4 | Webhook → Jenkins (JCasC): guard → tests in the image build → Trivy → Docker Hub → GitOps commit → Argo CD → verify | ✅ |
| Containerization & Kubernetes orchestration | 5 | Multi-stage Docker image, Compose stacks, kind, Helm chart, Argo Rollouts canary, HPA, Traefik | ✅ |
| Configuration management / IaC | 2 | `ansible/site.yml` (12 tagged, idempotent roles), Helm, JCasC | ✅ |
| Monitoring & observability | 3 | Prometheus + Grafana (SLO/canary dashboard), ELK + Filebeat + Kibana dashboard, version labels on every signal | ✅ |
| Cutting-edge extension (≥ 1 required) | 4 | Argo CD GitOps + Argo Rollouts canary with an answer-quality gate; HashiCorp Vault; MLflow lineage; Trivy gate | ✅ |
| Report, live demo & individual viva | 2 | Report + contribution statement (`docs/report/`, PDFs built into `reports/`); demo runbook `docs/DEMO.md` | 🚧 Phase 5 |

Other requirements from the brief: laptop-only on a local cluster ✅; minimum specs documented (README) ✅;
a screen-recorded backup of a full pipeline run (📋, recorded by the team); signed contribution statement
(📋, drafted in `docs/report/CONTRIBUTIONS.md`, to be signed).

---|---|---|---|
| Working pipeline: webhook → Jenkins → tests → Docker Hub → deploy | 20 | `Jenkinsfile`, ngrok webhook, Docker Hub, Argo CD, kind | ✅ (webhook live since Dec 6; push → promoted through the canary in ~6 min) |
| Change visible after refresh | ↑ | Release note in the UI and the `/api/version` header (`app_version`, `revision`) | ✅ |
| Logs in ELK + Kibana dashboard | ↑ | JSON logs → Filebeat → Elasticsearch → Kibana dashboard | ✅ |
| Docker Compose | ↑ | Local stack (`docker-compose.yml`) and host infra stacks (Jenkins, ELK, Vault, MLflow, artifact server) | ✅ |
| Ansible | ↑ / 3 | `ansible/site.yml`: 12 modular, tagged roles that provision the whole platform; idempotent (changed=0 on a running platform) | ✅ |
| Kubernetes | ↑ | kind cluster, Helm chart, Argo CD, Argo Rollouts canary | ✅ |
| Vault, Ansible roles, HPA | 3 | Vault (Jenkins via AppRole + JCasC, pods via Agent Injector + Kubernetes auth), modular roles, HPA on the Rollout | ✅ |
| Innovation | 2 | ML-aware canary (golden-question analysis that proves it graded the canary), version-labelled telemetry, verifiable-reward self-training, model warm-up before readiness | ✅ |
| Domain / MLOps | 5 | Evaluation harness, offline gate, rejection sampling + LoRA, external benchmarks (Spider dev, BIRD mini-dev), MLflow lineage, adapter registry | ✅ (adapters trained 0.629 → 0.971 and gated in the canary; MLflow lineage of both runs) / 📋 (external benchmarks) |

---

## 2. Constraints and key decisions

**Environment.** One laptop runs everything. It runs Ubuntu natively (22.04 LTS, not in a VM)
with Docker Engine. It has 15 GB RAM, an RTX 4070 Laptop GPU with 8 GB (exposed to containers
through the NVIDIA Container Toolkit), and a Ryzen 7 with 8 cores. RAM is the scarce resource,
and every component below has a memory budget (§7.15).

| # | Decision | Alternatives | Why |
|---|---|---|---|
| D1 | **One Git repo.** Argo CD watches only `deploy/`. Jenkins skips commits that touch only `deploy/`/`docs/`, commits by `loopserve-bot`, and `[skip ci]` | App repo + config repo | One place to grade and review. Loop prevention is explicit and cheap. |
| D2 | **Qwen2.5-Coder-0.5B-Instruct (Q8_0 GGUF) on the llama.cpp server**, pinned to `b12627`, as a **sidecar** | vLLM, Ollama, HF pipeline in-process | Runs on CPU at ~0.5 s p50. Has an OpenAI-compatible API, a native `--lora`, Prometheus `--metrics`, and prompt caching. The sidecar keeps the API image small (~200 MB). |
| D3 | **Defence in depth for SQL**: AST guard + read-only connection + SQLite authorizer + timeout + row cap | Trust the model / regex filters | A model can always emit `DROP TABLE`. Each layer is tested on its own. |
| D4 | **Execution accuracy** (compare result sets), not string match | Exact match, BLEU | Many SQL strings are correct. Only results matter to the user. |
| D5 | **Template-generated dataset** from a deterministic DB, with held-out templates | Spider/BIRD | Small enough to train and evaluate on a laptop. No leakage by construction. Unseen templates measure generalisation. |
| D6 | **Rejection sampling (expert iteration) + LoRA SFT** | RLHF/PPO/GRPO | The reward (result match) is verifiable and cheap. SFT on verified samples is stable and fits in 8 GB. |
| D7 | **Containerised Jenkins with JCasC** on port **8085** (8080 is used by another project's Jenkins on the laptop) | Jenkins installed via apt | Reproducible from the repo, provisioned by Ansible, uses the host Docker through the socket. |
| D8 | **kind** (single node) + **Traefik** ingress, published on `127.0.0.1:8088/8443` (host 80/443 are taken) | minikube, k3s; ingress-nginx | Declarative cluster config, port mappings, easy to recreate. ingress-nginx was the original plan, but it was retired and archived in March 2026 (no security fixes). Traefik serves plain Ingress objects. |
| D9 | **Argo Rollouts canary with Traefik traffic splitting** (Phase 3) | Plain Deployment, Flagger | Weight-based canary with AnalysisTemplates (Prometheus + Job), first-class abort/rollback. Argo Rollouts supports Traefik natively. Built in Phase 3 ✅. |
| D10 | **ELK on the host via Docker Compose**; Filebeat as a DaemonSet in kind | ELK inside k8s | Satisfies the Docker Compose requirement and keeps the ~2.5 GB Elasticsearch/Kibana outside the cluster's budget. |
| D11 | **Ansible on the Ubuntu host** (`connection: local`, collections `community.docker` + `kubernetes.core`) | Shell scripts | Idempotent, modular roles, as the rubric asks. The control node and the target are the same laptop. |
| D12 | **Everything on one Ubuntu laptop**, including training on its GPU | Remote GPU cluster, Windows + WSL2 | One machine, no copying artifacts around. The workload is small (0.5B model, ~350 questions). |
| D13 | **Model artifacts never in Git.** Adapters are served by a read-only file server that wants a token from Vault, and their sha256 is checked at pod start; MLflow keeps a copy with each run's lineage | MinIO, Git LFS, baked into images | Large binaries stay out of Git. The planned MinIO was dropped: its community images stopped being published in late 2025. Cosign signing was dropped with the training pipeline (the existing adapters are used as they are) |
| D14 | **External benchmarks, evaluation only:** Spider dev + BIRD mini-dev | Also train on Spider; synthetic data only | The synthetic set measures the product domain. Public benchmarks show whether the numbers hold outside it, and they catch fine-tuning that hurts general SQL ability. Training stays small enough for the laptop. |
| D15 | **Test pyramid with a coverage floor**, enforced in the Docker `test` stage | Ad-hoc tests | Code, data, model, infrastructure and deployment each have their own checks. Regressions fail the build, not the demo. |

---

## 3. Architecture (high-level design)

```mermaid
flowchart LR
  dev[Developer] -->|git push| gh[(GitHub<br/>SPE_Project)]
  gh -->|webhook via ngrok| jenkins[Jenkins<br/>JCasC, :8085]
  jenkins -->|docker build --target test| tests[ruff + pytest]
  jenkins -->|push :sha| hub[(Docker Hub)]
  jenkins -->|bot commit: bump tag in deploy/| gh
  vault[Vault] -.->|Docker Hub / GitHub creds| jenkins

  subgraph kind[kind cluster]
    argocd[Argo CD] -->|sync deploy/| rollout
    subgraph rollout[Rollout: loopserve]
      direction TB
      init[init: vault-agent token, then fetch adapter<br/>sha256 verify] --> api[api: FastAPI<br/>guard + executor]
      api <-->|/v1/chat/completions| llm[llama-server sidecar<br/>Qwen 0.5B + LoRA]
    end
    ingress[Traefik ingress<br/>canary weights] --> rollout
    rollouts[Argo Rollouts] -->|AnalysisRun| analysis[golden-question Job<br/>+ Prometheus SLOs]
    prom[Prometheus] -->|scrape /metrics| rollout
    grafana[Grafana] --> prom
    filebeat[Filebeat DaemonSet] -->|container logs| es
    hpa[HPA] --> rollout
    vaultagent[Vault Agent Injector] -.-> init
  end

  gh -->|watch deploy/| argocd
  hub -->|pull| rollout
  user[User browser] --> ingress

  subgraph host[Host Docker Compose]
    es[Elasticsearch] --> kibana[Kibana]
    artifacts[(Artifact server<br/>adapters, token from Vault)]
    mlflow[MLflow<br/>run lineage]
  end
  init -->|download| artifacts

  subgraph train[Training on the laptop GPU]
    pipeline[train.pipeline<br/>sample → verify → LoRA → gate → GGUF]
  end
  pipeline -->|adapter + metadata| artifacts
  pipeline -->|params, metrics, lineage| mlflow
```

### 3.1 Where things run

| Component | Runs in | Exposed at | Status |
|---|---|---|---|
| LoopServe API + llama-server | Docker Compose (dev) / kind Rollout (prod-like) | `localhost:8000` / http://loopserve.localhost:8088 (+ `stable.` / `canary.` hosts) | ✅ / ✅ |
| Jenkins (+ ngrok tunnel) | Host Docker Compose (`infra/jenkins`) | http://localhost:8085; public `https://<ngrok domain>/github-webhook/` (only that path) | ✅ |
| Elasticsearch + Kibana | Host Docker Compose (`infra/elk`) | `localhost:9200`, http://localhost:5601 | ✅ |
| Argo CD | kind | http://argocd.localhost:8088 | ✅ |
| Prometheus, Grafana | kind | http://prometheus.localhost:8088, http://grafana.localhost:8088 | ✅ |
| Traefik, Filebeat | kind | ports 80/443 of the node → 127.0.0.1:8088/8443 | ✅ |
| Argo Rollouts (+ dashboard), metrics-server | kind | http://rollouts.localhost:8088 | ✅ |
| Adapter file server | Host Docker Compose (`infra/artifacts`) | `http://loopserve-artifacts` on the kind network | ✅ |
| Vault server | Host Docker Compose (`infra/vault`) | http://127.0.0.1:8200 (UI); `loopserve-vault:8200` on the kind network | ✅ |
| Vault Agent Injector | kind | — | ✅ |
| MLflow | Host Docker Compose (`infra/mlflow`) | http://localhost:5000 | ✅ |
| Training | `docker run --gpus all loopserve-train:gpu` | — | ✅ |

The host Compose stacks join the `kind` Docker network, so pods reach them by container
name (Filebeat writes to `http://loopserve-es:9200`) and Jenkins reaches the cluster's ingress at
`http://loopserve-control-plane`, with no host port tricks. `*.localhost` names resolve to
127.0.0.1 in browsers without editing `/etc/hosts`. Bring-up order and credentials:
[infra/README.md](../infra/README.md).

### 3.2 Request flow

```mermaid
sequenceDiagram
  participant U as User / UI
  participant A as API (FastAPI)
  participant L as llama-server
  participant G as SQL guard
  participant D as SQLite (read-only)
  U->>A: POST /api/query {question}
  A->>L: chat completion (schema prompt, T=0, cache_prompt)
  L-->>A: text
  A->>A: extract_sql(text)
  A->>G: validate_sql(sql)
  alt invalid or unsafe
    G-->>A: category + reason
    A-->>U: status=invalid_sql / unsafe_sql (never executed)
  else ok
    A->>D: execute (authorizer, timeout, row cap)
    D-->>A: rows / error / timeout
    opt SELF_REPAIR and (invalid_sql or execution_error)
      A->>L: repair prompt (question, bad SQL, error)
      A->>D: re-validate + execute once
    end
    A-->>U: status, sql, columns, rows, timings, served_by
  end
  Note over A: one JSON log line + Prometheus metrics per request, labelled with version
```

### 3.3 CI/CD flow (code change)

```mermaid
sequenceDiagram
  participant Dev
  participant GH as GitHub
  participant J as Jenkins
  participant DH as Docker Hub
  participant CD as Argo CD
  participant R as Argo Rollouts
  Dev->>GH: push to main
  GH->>J: webhook (ngrok)
  J->>J: skip if bot / [skip ci] / only deploy/ or docs/
  J->>J: docker build --target test (ruff + pytest + coverage)
  J->>J: docker build --target runtime, Trivy scan
  J->>DH: push loopserve-api:<sha>
  J->>GH: loopserve-bot commit "deploy: api <sha> [skip ci]"
  GH-->>CD: deploy/ changed
  CD->>R: apply new Rollout spec
  R->>R: 20% canary → analysis → 50% → analysis → 100%
  alt analysis fails
    R->>R: abort, traffic back to stable (automatic rollback)
  end
  J->>CD: wait for Healthy/Synced, smoke-test /api/version == <sha>
```

**Built ✅** (Phase 2 pipeline, Phase 3 canary). Jenkins' Verify stage polls
`stable.loopserve.localhost` until `app_version` is the new `<version>-<sha>`, which happens only
after the last analysis step promotes the canary, then sends one smoke query. Measured on the
laptop: push to tests-scanned-pushed in ~1.5 min, then the canary takes 4.5–5 min to promote
(20% + golden Job ~1 min, 60 s pause, SLO analysis 2 min). A failing canary aborts in under
1.5 min and stable never changes.

### 3.4 Model update flow (MLOps loop)

1. Run `train.pipeline` on the laptop GPU (done twice on Nov 29; no retraining is planned).
2. **Rejection sampling:** the current champion samples k=8 SQL candidates per training
   question. A candidate is kept only if its result set equals the gold result.
3. **LoRA SFT** on gold + verified samples (prompt tokens masked).
4. **Offline gate** on the held-out test split. The candidate must:
   - reach accuracy ≥ 0.60,
   - be no more than 1 point worse than the champion,
   - keep the invalid-SQL rate ≤ 0.15.

   Exit code 2 means the gate failed and nothing is published.
5. **Publish:**
   - Export the adapter to GGUF (`train/outputs/<version>/adapter.gguf`).
   - Copy it to `adapters/<version>/`, which the artifact server serves to pods that hold the token from Vault.
   - Log params, metrics, lineage and files to MLflow (`ansible-playbook site.yml --tags mlflow`).
6. A **deploy commit** sets `adapter.version` and `adapter.sha256` in `deploy/`. The rollout uses the same
   canary, and the golden-question Job measures the adapter **as served** (quantized base
   + LoRA on CPU).
7. If the golden accuracy drops below the threshold, the rollout aborts and stable keeps serving.

`--degrade 0.6` builds a deliberately bad adapter (shuffled labels) to demo step 7.

### 3.5 Observability

| Signal | Path | Used for |
|---|---|---|
| Logs | stdout JSON → Filebeat (decode JSON) → Elasticsearch `loopserve-*` → Kibana | Per-request debugging by `request_id`; dashboard of statuses, unsafe attempts, latency by version |
| Metrics | `/metrics` → ServiceMonitor → Prometheus → Grafana | SLO dashboard, canary analysis, HPA view |
| Version identity | `app_version`, `adapter_version`, `revision` on every log line, metric and response header | Comparing canary vs stable side by side |

---

## 4. Repository layout

```
loopserve/            FastAPI service, SQL safety, LLM client, evaluation harness   ✅
  static/             single-page UI                                                ✅
scripts/              deterministic DB + dataset generation                         ✅
                      + pipeline helpers: ci_guard, bump_image_tag, verify_deploy,
                        kibana_dashboard (dashboard as code)                        ✅
data/                 university.db, splits/*.jsonl, manifest.json (hashes)         ✅
tests/                pytest suite (404 default + 32 integration)                   ✅
benchmarks/           Spider dev + BIRD mini-dev: data/ gitignored, results/ committed  📋
train/                rejection sampling + LoRA pipeline, training image            ✅
Dockerfile            base → test → runtime (multi-stage)                           ✅
docker-compose*.yml   local stack: api + llama-server (+ adapter overlay)           ✅
Jenkinsfile           CI/CD pipeline                                                ✅
deploy/               GitOps source of truth, the ONLY path Argo CD watches         ✅
  charts/loopserve/   Helm chart: Rollout (canary), Services, Traefik routing,     ✅
                      AnalysisTemplates, HPA, loadgen, PVC, ServiceMonitor, Grafana dashboard
  env/local/values.yaml   image tag + adapter version (bumped by loopserve-bot)     ✅
  argocd/             Argo CD Application                                           ✅
infra/                kind config, platform Helm values, Compose stacks              ✅
  kind/  platform/  jenkins/  elk/  artifacts/  vault/  mlflow/
ansible/              site.yml + 12 roles that provision the platform               ✅
docs/                 this document, runbooks, screenshots                          ✅
```

---

## 5. Low-level design: application

### 5.1 Modules

| Module | Responsibility | Key interface |
|---|---|---|
| `config.py` | Typed, frozen settings from env vars | `Settings`, `get_settings()`, `Settings.served_by()` |
| `schema.py` | DDL, prompt schema, schema hash | `SCHEMA_DDL`, `SCHEMA_TABLES`, `ALL_COLUMNS`, `schema_version()`, `prompt_schema()` |
| `prompts.py` | Chat prompts and SQL extraction from model text | `build_messages(q)`, `build_repair_messages(q, sql, err)`, `extract_sql(text)` |
| `llm.py` | Model-server client (real and fake) | `LLMClient` protocol: `generate`, `repair`, `ready`; `LlamaServerClient`, `FakeLLMClient`, `make_client()` |
| `sql_guard.py` | Static SQL validation on the sqlglot AST | `validate_sql(sql) -> GuardResult(ok, sql, category, reason)` |
| `executor.py` | Read-only, time- and row-bounded execution | `execute_readonly(sql, db, timeout_ms, max_rows) -> QueryResult`; raises `QueryTimeout`, `QueryError` |
| `scoring.py` | Result-set comparison, SQL normalisation | `results_match(pred, gold, ordered)`, `has_top_level_order_by(sql)`, `normalize_sql(sql)` |
| `metrics.py` | Prometheus registry and metric objects | `REQUESTS`, `REQUEST_LATENCY`, `INFERENCE_LATENCY`, `SQL_EXECUTION_LATENCY`, `SELF_REPAIRS`, `BUILD_INFO` |
| `logging_utils.py` | JSON log formatter, uvicorn integration | `configure_logging(level, static_fields)` |
| `api.py` | HTTP app factory and the request pipeline | `create_app(settings=None, llm=None)` |
| `evaluation.py` | Evaluation harness + quality-gate CLI (offline, CI, canary) | `evaluate(examples, predict)`, `check_thresholds(report, ...)` |

### 5.2 HTTP API

| Method | Path | Response |
|---|---|---|
| `GET` | `/` | UI (static) |
| `GET` | `/healthz` | `200 {"status":"ok"}`, liveness only, no dependencies |
| `GET` | `/readyz` | `200` / `503 {"ready", "checks": {"database", "model"}}`, readiness (DB opens, llama-server `/health`) |
| `GET` | `/metrics` | Prometheus exposition |
| `GET` | `/api/version` | `app_version`, `adapter_version`, `revision`, `model_name`, `pod`, `schema_version` |
| `POST` | `/api/query` | See below |

`POST /api/query`:

- **Request body:** `{"question": str (3–500 chars)}`. A malformed body returns `422`.
- **Response fields:** `request_id`, `question`, `status`, `error`, `sql`, `columns`, `rows`,
  `truncated`, `repaired`, `timings_ms{total, inference, sql}`, `served_by{...}`.

| `status` | HTTP | Meaning |
|---|---|---|
| `ok` | 200 | SQL validated and executed |
| `invalid_sql` | 200 | Unparseable, not a SELECT, or unknown table/column. Not executed |
| `unsafe_sql` | 200 | Write/DDL/PRAGMA/ATTACH, multiple statements, system tables, forbidden functions. Not executed |
| `execution_error` | 200 | Valid by static checks but SQLite rejected it |
| `timeout` | 200 | Exceeded `SQL_TIMEOUT_MS` |
| `model_error` | 503 (500 if injected) | llama-server unreachable or failed. **The only status counted as a server error in SLOs** |

**Headers on every response:**
- `X-Request-ID`: the incoming value is propagated if present.
- `X-LoopServe-App-Version`, `X-LoopServe-Adapter`, `X-LoopServe-Revision`.

### 5.3 Configuration (env vars)

| Variable | Default | Notes |
|---|---|---|
| `DB_PATH` | `data/university.db` | Opened with `mode=ro` |
| `MAX_ROWS` / `SQL_TIMEOUT_MS` | `200` / `2000` | Executor bounds |
| `LLM_BACKEND` | `llama` | `fake` for tests |
| `LLM_URL` / `LLM_TIMEOUT_S` / `MAX_NEW_TOKENS` | `http://localhost:8080` / `60` / `200` | |
| `SELF_REPAIR` | `false` | One retry on `invalid_sql` / `execution_error` (+1.4 pt accuracy, +400 ms p95) |
| `APP_VERSION`, `MODEL_NAME`, `ADAPTER_VERSION`, `REVISION`, `POD_NAME` | | Version identity. In k8s, `REVISION` = Rollouts pod-template hash via the downward API |
| `LOG_LEVEL`, `LOG_QUESTIONS` | `INFO`, `true` | Question text can be dropped from logs |
| `FAULT_LATENCY_MS`, `FAULT_ERROR_RATE` | `0` | **Demo only.** Simulates a bad release for the rollback demo |

### 5.4 SQL safety layers

| Layer | Mechanism | Blocks |
|---|---|---|
| 1. Static guard | `sqlglot.parse(read="sqlite")`, then AST walk | More than one statement; any Insert/Update/Delete/Drop/Create/Alter/Pragma/Attach/Command node; a root other than SELECT/set-operation; tables outside the schema or CTEs; `sqlite_*` tables; schema-qualified names; unknown columns; table-valued functions (`pragma_*` → unsafe, others → invalid); `load_extension`, `readfile`, `writefile`, `edit`, `fts3_tokenizer`, `randomblob`, `zeroblob`. **Fails closed:** a parser `RecursionError` (≈50 nested calls) or any unexpected error → `invalid` |
| 2. Connection | `file:...?mode=ro` URI + `PRAGMA query_only=ON` | Any write, even if layer 1 is bypassed (tested) |
| 3. Authorizer | `sqlite3.set_authorizer`: allow only SELECT/READ (schema tables, CTEs)/FUNCTION (not forbidden)/RECURSIVE | Reading `sqlite_master`, every other action code |
| 4. Resource bounds | Progress handler deadline (every 1,000 VM ops) + `fetchmany(max_rows + 1)` | Runaway recursive CTEs, huge result sets |

### 5.5 Telemetry contract

**Prometheus metrics.** All carry the labels `app_version`, `adapter_version`, `revision`.

| Metric | Type | Extra labels |
|---|---|---|
| `loopserve_requests_total` | counter | `status` |
| `loopserve_request_latency_seconds` | histogram (0.05–30 s) | |
| `loopserve_inference_latency_seconds` | histogram | |
| `loopserve_sql_execution_seconds` | histogram (1 ms–2 s) | |
| `loopserve_self_repairs_total` | counter | `outcome` = fixed/failed |
| `loopserve_build_info` | gauge = 1 | `model_name`, `schema_version` |

llama-server's own `--metrics` (tokens/s, KV-cache usage) are scraped as well.

**Log event.** One JSON line per request, written to stdout:

```json
{"@timestamp": "...", "level": "INFO", "logger": "loopserve.api", "message": "query",
 "event": "query", "request_id": "...", "status": "ok", "http_status": 200,
 "question": "...", "sql": "...", "rows": 12, "repaired": false,
 "latency_ms": 612.4, "inference_ms": 540.1, "sql_ms": 1.3,
 "prompt_tokens": 701, "completion_tokens": 38,
 "app_version": "...", "adapter_version": "...", "revision": "...", "pod": "..."}
```

### 5.6 Data

**Database** (`scripts/build_db.py`, seed 816; content sha256 is pinned in a test):

| Table | Rows | Notes |
|---|---|---|
| departments | 8 | Unique names, building, budget |
| instructors | 42 | Distinct salaries (no ties at LIMIT boundaries) |
| students | 420 | Distinct 3-decimal GPAs; ~5% have no enrollments |
| courses | 46 | Two courses have a NULL instructor (tests outer joins) |
| enrollments | 2,042 | PK (student, course); Fall 2025 grades are NULL (in progress) |

**Dataset** (`scripts/make_dataset.py`): 52 question templates across categories (simple
filter, aggregation, group-by, join, multi-join, subquery, ordering/limit, NULL handling,
set operations). Each template has several paraphrases and parameter sets.

- **Instance filter:** an instance is kept only if its gold SQL passes the guard, executes,
  returns 1–200 rows, has no tie at the LIMIT boundary, and its normalised SQL is unique.
- **Splits are made by instance** (70/10/20), so paraphrases of one instance never cross
  splits. Train keeps every paraphrase; dev and test keep one.
- **5 templates are held out entirely** and appear only in test. They measure
  generalisation (`accuracy_unseen_templates`).

| Split | Examples | Notes |
|---|---|---|
| train | 349 | All paraphrases |
| dev | 23 | |
| test | 70 | 21 from unseen templates |
| golden | 30 | ⊂ test, round-robin by category (9 unseen). Used by the canary Job |

`data/manifest.json` stores the sha256 of every split, the DB hash and the schema version.
Tests fail if anything drifts or leaks.

**External benchmarks (evaluation only) 📋.** The synthetic set measures the product domain.
Two public benchmarks show whether the numbers hold outside it:

| Benchmark | Size | Databases | Why |
|---|---|---|---|
| Spider dev (Yu et al., 2018) | 1,034 questions | 20 SQLite DBs, none of them in Spider train | The standard cross-domain text-to-SQL benchmark |
| BIRD mini-dev (Li et al., 2023) | 500 questions (simple / moderate / challenging) | Larger, messier real-world SQLite DBs; each question comes with an "evidence" hint | Harder and closer to real data |

- **Raw data is downloaded, not committed.** `scripts/fetch_benchmarks.py` downloads both into a
  gitignored `benchmarks/data/` folder and checks pinned sha256 hashes, so every machine gets the same
  files with one command. The reasons: the SQLite databases are hundreds of MB (BIRD is over 1 GB),
  some single files may hit GitHub's 100 MB limit, and Jenkins clones the repo on every build. Both
  datasets are CC BY-SA 4.0; attribution goes in the README.
- **Results are committed and shown.** Each run writes a small summary to
  `benchmarks/results/<model>-<benchmark>.json`, which is tracked in git (unlike `reports/`). The summary
  holds the score, n, per-difficulty breakdown, model and adapter version, git SHA, date and the data
  sha256. A results table (base vs each adapter, Spider vs BIRD, with the contamination caveat) is kept
  in the README and in §8, and goes into the final report. Training runs also log the same metrics to
  MLflow.
- **Prompting.** For each database, the prompt schema is read from its DDL (`sqlite_master`).
  BIRD's evidence hint is included in the prompt, as is standard.
- **Execution.** Benchmark queries run through the same read-only executor, with that
  database's tables as the allow-list. The serving guard keeps the fixed university schema.
- **Scoring.** We use our own execution-accuracy scorer. It is close to, but not identical to,
  the official scripts (Spider's test-suite accuracy, BIRD's EX), so the numbers are reported
  as "LoopServe EX".
- **Contamination caveat.** Both datasets are public, and Qwen2.5-Coder may have seen them in
  pre-training, so absolute scores may be inflated. The comparison that matters is base vs
  fine-tuned on the same data.

### 5.7 Evaluation and gates

**Execution accuracy:** the predicted rows equal the gold rows.

- Comparison is a multiset, unless the gold query has a top-level `ORDER BY`, in which case order counts.
- Column order is tolerated.
- Floats are rounded to 4 decimal places.
- Gold results are computed with the same executor.

`python -m loopserve.evaluation` reports:
- accuracy (overall, seen and unseen templates, by category),
- exact match,
- valid / invalid / unsafe / model-error rates,
- latency p50 / p95 / mean,
- per-example rows.

It exits with code 1 if a threshold fails. The same CLI is used in four places:

| Where | Target | Gate |
|---|---|---|
| Baseline / manual | `--target api` or `llm` | Report only |
| Offline training gate (`train.pipeline`) | HF model on GPU, candidate vs champion | min accuracy 0.60, max drop 0.01, max invalid 0.15 |
| Canary AnalysisTemplate (Job) | `--target api --url http://loopserve-canary:8000 --split golden` | Min golden accuracy and max invalid rate, calibrated from the stable version (📋) |
| External benchmarks (offline, part of the training gate) | Spider dev and BIRD mini-dev, HF model on GPU | The candidate may not fall more than 2 points below the champion on either (paired comparison, same hardware). The base-model baseline is report-only (📋) |

### 5.8 Training pipeline (`train/`)

| Step | Code | Output in `train/outputs/<version>/` |
|---|---|---|
| Provenance | `common.git_sha`, data/schema hashes, seed | `metadata.json` |
| Rejection sampling (k=8, T=0.8, top-p 0.95) | `sample_candidates.rejection_sample` | `candidates.jsonl`, `sampling_stats.json` (acceptance rate, pass@k) |
| SFT set (gold + ≤2 distinct verified samples per question) | `build_sft_rows` | `sft.jsonl` |
| LoRA (r=16, α=32, dropout 0.05, all attention + MLP projections; 3 epochs, lr 2e-4, batch 2 × accum 8) | `train_lora.train_lora` | `adapter/`, `train_log.json` |
| Champion vs candidate on test (greedy) | `evaluation.evaluate` | `eval_champion.json`, `eval_candidate.json` |
| Gate | `evaluation.check_thresholds` | `gate.json`, exit 0 or 2 |
| GGUF export (pinned llama.cpp `convert_lora_to_gguf.py`, f16) | `pipeline.export_gguf` | `adapter.gguf` (~18 MB) |
| Tracking | `mlflow_log.log_run` (if `MLFLOW_TRACKING_URI` is set) | MLflow run |

**Version names:**
- Adapters: `aYYYYMMDD-HHMM` (UTC), with a `-smoke` or `-degraded` suffix where it applies.
- Images: tagged with the git short SHA.

---

## 6. Low-level design: platform

### 6.1 Container images

| Image | Base | Contents | Size |
|---|---|---|---|
| `loopserve-api` (target `runtime`) | python:3.12-slim | App + DB, non-root uid 10001, `HEALTHCHECK /healthz` | ~200 MB |
| target `test` | same `base` stage | + dev deps, tests; `ruff check && pytest --cov` run **during the build** | CI only |
| `ghcr.io/ggml-org/llama.cpp:server-b12627` | upstream, pinned | llama-server | — |
| `loopserve-train:gpu` / `:cpu` | python:3.12-slim + torch 2.15 (cu132 / cpu) | Training deps, pinned llama.cpp source for the GGUF converter | 7.0 / 2.4 GB |

### 6.2 Kubernetes objects (Helm chart `deploy/charts/loopserve`)

**Built ✅** (Phase 2, converted to a canary in Phase 3; render-tested in `tests/test_chart.py`):

| Object | Spec highlights |
|---|---|
| `Rollout loopserve` | Canary with `trafficRouting.traefik` (weighted TraefikService). Steps: `setWeight 20 → analysis golden → setWeight 50 → pause 60s → analysis slo → 100`. No `replicas` field while the HPA is on (Argo CD would otherwise reset the HPA's choice) |
| Pod: init `fetch-model` | Downloads the base GGUF from Hugging Face and, if `adapter.version` isn't `base`, `adapters/<v>/adapter.gguf` from the artifact server into the PVC; checks every file's sha256 on every start. A non-base adapter without a 64-hex `adapter.sha256` doesn't render |
| Pod: `api` container | Release image; `REVISION` ← label `rollouts-pod-template-hash` and `POD_NAME` via the downward API; `LLM_SLOTS` = llama-server `-np`. Non-root uid 10001, read-only root filesystem, all capabilities dropped. `/readyz` stays 503 until every llama-server slot is warm |
| Pod: `llm` sidecar | `llama-server -m /models/base.gguf [--lora /models/adapters/<v>/adapter.gguf] --metrics -c 4096 -np 2 -t 4`; startup probe allows 5 min |
| `Service loopserve-stable` / `-canary` / `loopserve` | Rollouts adds the ReplicaSet hash to the stable and canary selectors. `loopserve` selects every pod and is the only one the ServiceMonitor scrapes (label `loopserve/service: metrics`) |
| `TraefikService loopserve` + `IngressRoute loopserve` | `loopserve.localhost` → weighted stable/canary (Rollouts sets the weights); `stable.loopserve.localhost` and `canary.loopserve.localhost` → one side directly |
| `AnalysisTemplate loopserve-golden` | Job with the release image: `loopserve.evaluation --split golden --target api --url http://loopserve-canary:8000 --min-accuracy 0.6 --max-invalid-rate 0.2 --max-model-error-rate 0 --expect-revision {{args.revision}} --wait-for-revision 240`; `backoffLimit: 0` |
| `AnalysisTemplate loopserve-slo` | Prometheus, 4 × 30 s, `failureLimit 1`: model_error ratio ≤ 0.05 and `histogram_quantile(0.95, …)` < 5 s, both on `revision="{{args.revision}}"`; no traffic counts as passing |
| `HorizontalPodAutoscaler loopserve` | `scaleTargetRef: Rollout/loopserve`, CPU 70% of requests, min 1, max 3 |
| `PersistentVolumeClaim loopserve-models` | 2 Gi, kept on uninstall; shared by every pod on the single node (base model + adapters) |
| `ServiceMonitor loopserve` | Rendered only when the Prometheus CRDs exist; scrapes `http` and `llm-metrics` every 15 s |
| `ConfigMap loopserve-grafana-dashboard` | Label `grafana_dashboard: "1"`; JSON generated by `scripts/grafana_dashboard.py` |
| `Deployment loopserve-loadgen` (off by default) | curl loop through Traefik with the weighted host, so the canary gets its share and the HPA has load |

Vault-injected credentials landed in Phase 4 (the `vault.*` values); MinIO and Cosign were dropped (§2, D13).

### 6.3 Jenkins pipelines

**Jenkins itself ✅** (`infra/jenkins/`): Jenkins LTS 2.580.3 in Docker with 76 pinned plugins.
`casc.yaml` (JCasC) defines the admin user, the security settings (no sign-up, no anonymous read),
the credentials, the webhook secret and the `loopserve` pipeline job; nothing is configured in the
UI. Secrets reach JCasC as environment variables from the gitignored `.env` (Vault replaces this in
Phase 4). Builds use the host Docker daemon through the socket. The container joins the `kind`
network for the Verify stage.

**Webhook ✅ (path) / 🚧 (registration).** An ngrok container tunnels
`https://<NGROK_DOMAIN>/github-webhook/` to Jenkins. Its traffic policy
(`infra/jenkins/ngrok-policy.yml`) answers every other path with 404, so the Jenkins UI is never
public. Deliveries must be HMAC-signed with `GITHUB_WEBHOOK_SECRET`. The repo owner has to add the
webhook in GitHub (admin rights); until then builds are started by hand.

**`Jenkinsfile` ✅.** The decisions live in tested Python scripts, not Groovy:

| Stage | Action |
|---|---|
| Guard | `scripts/ci_guard.py`: `NOT_BUILT` if the author is `loopserve-bot`, the **subject line** has `[skip ci]`, or every file changed since the last successful build is under `deploy/` or `docs/` (or is a top-level `.md`). An unknown range builds. `FORCE_BUILD` overrides |
| Test | `docker build --target test .`: ruff + all default tests + 95% coverage floor inside the build |
| Build | `docker build --target runtime --build-arg APP_VERSION=<ver>-<sha> -t codetuscan/loopserve-api:<sha> .` |
| Scan | Trivy 0.76.2: table of HIGH/CRITICAL; fails on CRITICAL with a fix available |
| Push | Docker Hub login (credential `dockerhub`) into a per-build `DOCKER_CONFIG`, removed afterwards |
| Deploy (GitOps) | `scripts/bump_image_tag.py` rewrites the one `image.tag` line in `deploy/env/local/values.yaml`; commit `deploy: api <sha> [skip ci]` as `loopserve-bot` on top of the latest `main` (3 retries); push with credential `github-bot` |
| Verify | `scripts/verify_deploy.py`: poll `/api/version` through the ingress until `app_version` = `<ver>-<sha>` (15 min limit), then a smoke query must return `status: ok` |

**`Jenkinsfile.train`: dropped.** The two adapters trained on Nov 29 are used for the demo, and this
laptop has no GPU driver. Retraining stays a manual `train.pipeline` run (§5.8); its output is logged
to MLflow with `python -m train.mlflow_log` and shipped by a deploy commit (§3.4).

### 6.4 Secrets (Vault) ✅

Vault 2.2.2 runs on the host (Compose, on the kind network) in server mode with file storage. The
Ansible `vault` role initialises it once (one key share: a single-person laptop setup), keeps the
unseal key and root token in a gitignored, owner-only `.vault/init.json`, and unseals it after every restart.

| Path | Holds | Consumer | Auth method | Policy |
|---|---|---|---|---|
| `secret/loopserve/jenkins` | Docker Hub token, GitHub bot token, webhook secret, admin password | Jenkins at start (JCasC Vault plugin, `CASC_VAULT_PATHS`) | AppRole `jenkins` (1 h tokens) | read this path only |
| `secret/loopserve/artifacts` | bearer token of the adapter server | LoopServe pods, before `fetch-model` | Kubernetes auth: service account `loopserve`, namespace `loopserve`; Agent Injector init container (`agent-init-first`, no sidecar) | read this path only |

- Jenkins' container environment holds only the AppRole login (`VAULT_JENKINS_*`, written to `.env`
  by the role); `casc.yaml` is unchanged, its `${...}` now resolve from Vault.
- The artifact server gets its copy of the token from Vault at start (Ansible) and answers 401 without it.
- The first run seeds Jenkins' secrets from `.env`; after that Vault is the source of truth.
- Verified: the AppRole reads its 6 secrets, gets 403 on the artifact token and on writes; a pod got
  the token from the injector before its download; without the token the server answers 401.

### 6.5 Ansible roles ✅

`ansible/site.yml` runs against the laptop itself (`ansible_connection: local`). Modules that only
need the CLI tools already installed: `kubernetes.core.helm` / `helm_repository`, `community.docker.docker_compose_v2`,
`ansible.builtin.uri` (Vault's HTTP API) and `kubectl apply` with real changed detection.

| Role (tag) | Does |
|---|---|
| `preflight` (always) | Checks the tools, the secrets in `.env`, the adapters and free RAM before changing anything |
| `kind_cluster` (cluster) | Creates the cluster if missing, starts a stopped node, waits until Ready |
| `vault` (vault) | Vault server; init/unseal; KV v2, AppRole, Kubernetes auth; policies; seeds secrets; Jenkins' AppRole login; the Agent Injector |
| `traefik` (ingress), `monitoring`, `argo_rollouts` (rollouts), `metrics_server` (hpa) | One Helm release each, via the shared `helm_release` role (version + values file from `group_vars/all.yml`, retries on slow chart downloads) |
| `artifacts` | Adapter file server, started with its token read from Vault |
| `argocd` | Argo CD + the `loopserve` Application; waits until Synced/Healthy |
| `jenkins` | Jenkins (JCasC, Vault login) + ngrok; waits for the login page |
| `elk` | Elasticsearch + Kibana, Filebeat DaemonSet, Kibana dashboard import |
| `mlflow` | MLflow server; logs every run in `train/outputs` it doesn't have yet |

Verified: a full run on the live platform reports **ok=63 changed=0 failed=0**; removing the artifact
server, ELK and Filebeat and running `--tags artifacts,elk` recreated them (changed=3).

### 6.6 Versioning and provenance

| Artifact | Identity | Recorded in |
|---|---|---|
| Code / API image | git short SHA (`APP_VERSION=<semver>-<sha>`) | Image tag, `/api/version`, logs, metrics |
| Running ReplicaSet | Rollouts pod-template hash | `revision` label on logs and metrics |
| Adapter | `aYYYYMMDD-HHMM` + sha256 | `metadata.json` (git SHA, data hashes, schema version, seed, config, metrics), MLflow run (tags, params, metrics, loss curve, files), `deploy/env/local` (version + sha256 being served) |
| Dataset / DB | sha256 per file | `data/manifest.json`, enforced by tests |
| Base model | Q8_0 GGUF sha256 `e1a77721…` | Compose download step / init container |

### 6.7 Resource budget (laptop, ~12 GB usable after the OS)

| Component | Planned | Measured (Phase 2, 2026-12-04) |
|---|---|---|
| kind node: control plane, Traefik, Argo CD, Prometheus, Grafana, Filebeat (+ Rollouts, Vault later) | ~3 GB | ~2.9 GB including one LoopServe pod |
| LoopServe pods (~1 GB each; 2–3 during canary/HPA) | ~2–3 GB | ~0.9 GB per pod (in the line above) |
| Elasticsearch (heap 512 MB, limit 1.2 GB) + Kibana (V8 heap 1 GB, limit 1.4 GB) | ~2.5 GB | ~2.1 GB |
| Jenkins + a build | ~1–2 GB | ~0.7 GB idle |
| Vault + Agent Injector | — | ~0.15 GB |
| MLflow (job runner off) | ~0.5 GB | ~0.45 GB (1.85 GB with MLflow 3's default background job runner) |

Training (~4–6 GB) is not run while the full stack is up. In practice the desktop apps matter
as much as the stack: with Chrome, ChatGPT and an IDE open there was too little RAM left for ELK.
Close them before demos.

On 2026-12-10, with the full platform plus VS Code, ChatGPT and Chrome open, the laptop ran out of
memory: swap filled, the load average reached ~250, and cluster pods were killed and restarted for
over an hour. Pausing ELK recovered it within minutes. The platform alone fits; it doesn't fit next
to several heavy desktop apps.

---

## 7. Plan and milestones

| Phase | Scope | Target | Status |
|---|---|---|---|
| 0 | Repo, deterministic DB + dataset, SQL safety, API, UI, tests, Dockerfile, Compose stack | Nov 22 | ✅ |
| 1 | Baseline evaluation; training pipeline; GPU smoke run on the laptop; adapter served by llama.cpp | Nov 23 | ✅ |
| 1.5 | Move to Ubuntu: environment setup (Docker Engine, venv; NVIDIA driver + Container Toolkit pending). **Testing pass** (§9): fill coverage gaps, fuzz and security suites, dataset-regeneration test, model-server integration test, coverage floor in CI | Nov 25 | ✅ (GPU driver 📋) |
| 2 | Jenkins (JCasC) + ngrok webhook; Docker Hub; kind + ingress; Helm chart; Argo CD; Prometheus/Grafana; ELK + Filebeat + Kibana dashboard | **Nov 25** | ✅ Dec 4 (webhook registration 🚧: the repo owner adds it) |
| 3 | Argo Rollouts canary + AnalysisTemplates (SLO + golden Job); rollback demos (fault injection, degraded adapter); Grafana dashboards; HPA + loadgen; external benchmark harness + base-model baselines (Spider dev, BIRD mini-dev) | **Dec 2** | ✅ Dec 8 except the benchmark harness (📋); committed locally, not yet pushed |
| 4 | Vault (Jenkins + Agent Injector); Ansible roles for the whole platform; MLflow server with the trained runs | **Dec 6** | ✅ Dec 10. Dropped: `Jenkinsfile.train` and Cosign (no training; existing adapters used), MinIO (community images discontinued) |
| 5 | Report (4–6 pages) + contribution statement, demo runbook, screenshots, demo rehearsal, backup recording | Dec 7+ | 🚧 report, statement, runbook and screenshots done; full end-to-end check Dec 15 (below). Left: roll numbers, signatures, backup recording |

Ordering principle: the delivery pipeline (most of the rubric) comes first, so the ML work can slip without
putting the core marks at risk.

---

## 8. Results so far

Base model (no adapter), llama.cpp on CPU, test split (n=70):

| Metric | Base | Base + self-repair |
|---|---|---|
| Execution accuracy | **0.629** | 0.643 |
| Seen / unseen templates | 0.653 / 0.571 | — |
| Exact match | 0.129 | — |
| Invalid SQL rate | 0.157 | 0.114 |
| Unsafe SQL rate | 0.000 | 0.000 |
| Latency p50 / p95 | 548 / 998 ms | 572 / 1,401 ms |
| Weakest categories | multi-join 0.00, join 0.55 | |

Failure breakdown (26 of 70): 15 ran but returned the wrong answer, 6 were invalid SQL,
5 were execution errors.

**Trained adapters (2026-11-29, laptop RTX 4070, source commit `0fed276`).** Each full run takes
about 7 minutes: rejection sampling 2.6 min, LoRA training 6 min across 138 steps, evaluation and GGUF export
under 1 min.

| | Base | Adapter `a20261128-2043` | Degraded `a20261128-2051-degraded` |
|---|---|---|---|
| Training rows | — | 730 (349 gold + 381 verified samples) | 730, 60% of labels shuffled |
| Offline gate (HF bf16 on GPU, test) | 0.571 | **0.986 → passed** | 0.586 → **failed** (< 0.60), exit code 2 |
| **Served** (llama.cpp Q8 + LoRA on CPU, via the API): test accuracy | 0.629 | **0.971** | 0.529 |
| Served: unseen templates (n=21) | 0.571 | **1.000** | 0.524 |
| Served: invalid SQL rate | 0.157 | **0.000** | 0.000 |
| Served: golden accuracy (canary set, n=30) | 0.667 | **0.967** | 0.533 |
| Served: test p50 / p95 | 323 / 591 ms | 417 / 597 ms | 336 / 528 ms |

- **Sampling:** 2,792 candidates for 349 questions. 45.5% were accepted (their results matched the
  gold answer), and 85.4% of questions were solved at least once in 8 tries.
- **What improved:** multi-join and nested queries went from 0.00 to 1.00. The only test miss was
  `building = 'Gauss'` instead of `'Gauss Building'`. Exact SQL match is 0.66, so the model writes
  different SQL that gives the same result; it doesn't just copy the training queries.
- **The two eval setups differ:** the gate runs the HF model in bf16 on the GPU, while serving uses the
  Q8 GGUF on CPU. The absolute numbers differ a little (0.571 against 0.629 for the base model). Each
  setup compares its models fairly, because both sides of a comparison use the same setup.
- **Caveat:** this is in-domain synthetic data, with the same schema and question style as training.
  Spider and BIRD (below) will show whether general SQL ability held up.
- **Degraded adapter:** it is for the Phase 3 rollback demo. On the golden set it scores clearly below
  the base model (0.533 against 0.667), so the canary's golden-question check should abort it.
- **Integration:** the full `-m integration` suite (32 tests, including the attack questions) passes
  with the trained adapter served.
- **Where the files are:** adapters live in `train/outputs/<version>/` and `adapters/<version>/`, both
  gitignored. The artifact server serves `adapters/`, and MLflow keeps a copy with each run (Phase 4).
- **Memory fix:** the first full run ran out of GPU memory at batch 4, so training uses batch 2 × gradient
  accumulation 8 (still 16 per step).

**Delivery pipeline (Phase 2, 2026-12-04).** Build 3 delivered commit `fb38cbf` (a UI release-note
change) end to end:

| Step | Result |
|---|---|
| Guard | build: 8 code files changed since the last successful build |
| Test stage | 358 passed, coverage 98.9% |
| Trivy | 0 CRITICAL, 54 HIGH (reported, not blocking; mostly Debian base packages) |
| Docker Hub | `codetuscan/loopserve-api:fb38cbf` pushed |
| GitOps | `loopserve-bot` commit `a5efe29` (`deploy: api fb38cbf [skip ci]`), skipped by the guard as intended |
| Argo CD | synced, rolled out revision `58b859688d`, app Synced/Healthy |
| Verify | `/api/version` = `0.1.0-fb38cbf`; smoke query `SELECT count(*) FROM students` → `[[420]]` |
| Push → serving | 2 min 37 s |

Prometheus scrapes both containers, and `loopserve_build_info` carries the version labels. In
Kibana, the "LoopServe requests" dashboard shows each request with its status, SQL, latency,
`app_version` and `revision`. Model-written `DELETE FROM students` and `sqlite_master` queries
appear there as `unsafe_sql`.

Problems found while bringing the pipeline up (all fixed, each with a test where it applies):
- The guard searched the whole commit message for `[skip ci]`, so a commit whose body described the
  convention skipped its own build. Only the subject line counts now.
- Argo CD showed the app as Progressing forever because Traefik didn't write an address into the
  Ingress status. Traefik now reports `127.0.0.1`.
- Grafana 13 is OOM-killed at 256 Mi, and Kibana 9.5 runs out of V8 heap at 600 MB; both limits were raised.
- Kibana rejected the generated dashboard (HTTP 500) until each saved object carried its migration version.
- A duplicate `server:` key in a Helm values file silently dropped settings. A test now rejects
  duplicate keys in every config file.

**Canary releases (Phase 3, 2026-12-08, kind on the laptop, applied with `helm template | kubectl apply`
while Argo CD auto-sync was paused for local testing).** Images `p3-a` … `p3-d` were built locally and
loaded into kind; each release ran the full canary.

| Release | Golden Job (answered by the canary only) | SLO step | Outcome |
|---|---|---|---|
| Good code release (base model) | 0.667, 0 model errors, 30/30 from the canary revision | p95 1.9–2.4 s, 0 errors | promoted in 4 min 53 s |
| Faulty release (`faultErrorRate 0.5`) | 0.300, model errors 0.567 → failed | not reached | **aborted in 42 s**; users stayed on stable |
| Degraded adapter `a20261128-2051-degraded` | 0.533 < 0.6 → failed | not reached | **aborted in 63 s** |
| Adapter `a20261128-2043` | 0.967 | p95 2.4–3.0 s, 0 errors | promoted in 4 min 28 s; now production |

The golden scores match the ones measured when the adapters were trained (0.667 / 0.533 / 0.967), so
the gate measures the model as actually served. With load generator traffic the HPA went 1 → 3
replicas. After the final promotion, 109 requests had p50 1.06 s and p95 2.79 s.

Problems the demos found (all fixed, each with a regression test):
- **The golden Job graded the stable pods.** Rollouts points the canary Service at new pods only once
  they're ready, and the Job started before that, so a release failing half its requests passed with
  0 model errors. The evaluation now waits for the canary revision and fails on any answer from another.
- **Cold llama-server slots.** The first request on each of llama-server's 2 slots took 5–8 s and
  dominated p95. The API now warms every slot in parallel before `/readyz` passes.
- **The SLO was set too tight.** p95 < 3 s came from one idle pod. Under canary + loadgen traffic, good
  releases measured 2.7–3.5 s, and during the golden Job's burst up to 6.4 s. The SLO is now p95 < 5 s
  and runs at the 50% step on weighted traffic; llama-server threads went from 2 to 4.
- **The load generator never started.** The curl image's user is named (`curl_user`), so `runAsNonRoot`
  couldn't be verified; uid 100 is now explicit.

**Phase 4 (2026-12-10).** Pushed through the real pipeline; the canary promoted each release.

| Piece | Verified |
|---|---|
| Ansible | Full run on the live platform: ok=63, changed=0, failed=0. `--tags artifacts,elk` rebuilt removed layers (changed=3) |
| Vault + Jenkins | Jenkins build 13: Docker Hub login and the bot's GitHub push used credentials Jenkins read from Vault; nothing secret in its environment |
| Vault + pods | Revision `688b9bc76c`: `vault-agent-init` ran before `fetch-model` and rendered the token; golden 0.9667 from the canary; promoted |
| MLflow | Both runs logged: gate result, commit `0fed276`, the training GPU, accuracy vs the champion, 24 params, all files; a rerun skips them |

Found while building it (all fixed): Vault loaded its config twice when `-config` was passed on top of
the image's own; Ansible's `.values` reached the dict method instead of the key; MLflow 3.18's background
job runner pushed the server to 1.85 GB (off now: ~0.45 GB); two Vault existence checks would have printed
secret data with `-v` (now `no_log`, enforced by a test).

**End-to-end check (Phase 5, 2026-12-15),** after a cold start with `ansible-playbook site.yml`:

| Check | Result |
|---|---|
| Push → live | Webhook started build 17 in 8 s; 455 tests, 0 CRITICAL CVEs; golden 1.0 from the canary (30/30); live for all users 5 min 7 s after the push |
| Rollback | 50% injected model errors: golden 0.4, rollout aborted 42 s after apply; users stayed on stable |
| HPA | 1 → 3 pods during the golden Job's burst (CPU 103% of the 70% target) |
| Logs, Vault, MLflow | Requests in Kibana by revision; artifact server 401 without the token; both runs in MLflow |
| Ansible | Second full run: ok=64 changed=0 |

Found: the laptop booted with its clock 5.5 h fast and NTP set it back, so every pod's service-account
token was "not yet valid" and CoreDNS and the controllers crash-looped. The kind_cluster role now detects
that (CoreDNS not available) and recreates the pods. Also: the SLO analysis passes by default when there
is no traffic, so the demo runs the load generator.

**External benchmarks** (Spider dev, BIRD mini-dev) have not been run; the harness wasn't built.
The results table will live here and in the README, filled from the committed `benchmarks/results/` files:

| Model | LoopServe test EX | Spider dev (LoopServe EX) | BIRD mini-dev (LoopServe EX) |
|---|---|---|---|
| Base Qwen2.5-Coder-0.5B | 0.629 | 📋 | 📋 |
| + LoRA adapter `a20261128-2043` | 0.971 | 📋 | 📋 |

---

## 9. Testing strategy

Every phase ships with tests at the right level, and any regression fails the build.

### 9.1 Test levels

| Level | What it checks | Tooling | Runs | Status |
|---|---|---|---|---|
| Static | Python lint; Dockerfiles; YAML; Helm charts; Ansible; secrets in Git; image CVEs | ruff, hadolint, yamllint, `helm lint` + kubeconform, ansible-lint, gitleaks, Trivy | Every commit (Jenkins) | ruff ✅, Trivy ✅, YAML parse + duplicate keys ✅, rest 📋 |
| Unit | Guard accept/reject tables, executor bounds, writes blocked without the guard, scoring, SQL extraction, prompts, every API status path, metrics labels, fault injection | pytest, `FakeLLMClient` | Every commit (Docker `test` stage) | ✅ |
| Unit (gaps) | llama.cpp client (timeouts, bad responses) via `httpx.MockTransport`; evaluation CLI (flags, exit codes, baseline drop); training logic that needs no model (verification, SFT set building, label corruption, MLflow logging, version naming) | pytest | Every commit | ✅ |
| Property-based / fuzz | Random, token-soup, schema-shaped, mutated-gold and deeply nested SQL: the guard never crashes; nothing it accepts changes the DB (file hash unchanged); injected write/DDL fragments are always rejected; the executor alone never writes | Hypothesis (`ci` profile: 150 examples, derandomized; `HYPOTHESIS_PROFILE=thorough`: 3000) | Every commit | ✅ |
| Security (adversarial) | Prompt-injection questions and attack SQL (stacked queries, `sqlite_master`, `ATTACH`, `load_extension`, `pragma_*`, blob bombs, smuggling via comments/strings, runaway joins and recursive CTEs) sent through the full API. Each is either never executed or stopped by the bounds, and the DB is unchanged. Also: self-repair can't smuggle writes, log injection can't forge records | pytest red-team suite (`tests/test_security.py`); also run against the real model during integration | Every commit / integration | ✅ |
| Data integrity and reproducibility | Manifest/DB hashes, no train↔eval leakage, golden ⊂ test, unseen templates test-only, gold queries safe and non-empty. **Regenerating the DB and dataset in a temp dir reproduces the manifest exactly** | pytest | Every commit | ✅ |
| Contract | OpenAPI schema snapshot (`UPDATE_SNAPSHOTS=1` to refresh); response shape and version headers for each status | pytest | Every commit | ✅ |
| Integration | Compose stack with the real llama-server: `/readyz` is green, the golden split clears a floor (0.55; p95 < 3 s; no model errors), version headers are correct (`EXPECTED_APP_VERSION`), red-team questions against the real model | pytest `-m integration` (~25 s) | Locally ✅; Jenkins, after the image build 📋 | ✅ |
| Model quality | Execution accuracy on test (offline gate), golden (canary), and Spider dev + BIRD mini-dev (no regression) | `loopserve.evaluation` | Training pipeline / rollout | ✅ in-domain, 📋 benchmarks |
| Deployment | Helm render tests (image tag source, canary steps and thresholds, golden Job targets the canary revision, Traefik routing, adapter checksum required, HPA owns replicas, security contexts, llama.cpp build and model checksum consistent with Compose and training); post-deploy check on the stable host + smoke query; Rollout analysis on every release | `helm template` + pytest (`tests/test_chart.py`), Jenkins Verify stage, Argo Rollouts | Every commit / every deploy | ✅ |
| Provisioning (Ansible) | Every role exists and has its own tag; dependency order (Vault before its consumers); chart versions match the runbook; paths exist; Jenkins' compose needs only the Vault login; modules from pinned collections; command tasks report changes honestly; tasks touching secrets set `no_log`; Vault policies read-only and scoped; MLflow memory settings; `ansible-playbook --syntax-check` where Ansible is installed. Live: full run changed=0 | pytest (`tests/test_ansible.py`), ansible-playbook | Every commit / before demos | ✅ |
| Pipeline logic and config | Guard rules against a real git repo, tag bump, deploy check against a fake server (`tests/test_ci_scripts.py`); cross-file consistency of credential ids, image name, bumped values file vs the one Argo CD reads, kind node name, ngrok policy, pinned plugins (`tests/test_ci_config.py`); Kibana dashboard fields vs a real log line (`tests/test_kibana_dashboard.py`) | pytest | Every commit | ✅ |
| Rollback drills (end to end) | A fault-injected release and the degraded adapter must both abort automatically within a time limit | Run by hand against kind (§8: 42 s and 63 s); scripted e2e test 📋 | On demand, before demos | ✅ manual / 📋 scripted |
| Performance | p95 latency meets the SLO with N concurrent users; HPA adds replicas under load | Locust (or k6) | On demand | 📋 |

### 9.2 Conventions

- **Markers:**
  - default: fast unit tests, with no network and no model;
  - `integration`: needs the Compose stack;
  - `slow`: needs a model download or the GPU;
  - `e2e`: needs the kind cluster.
- **Coverage floor.** `--cov-fail-under=95` is enforced in the Docker `test` stage (with `ruff format --check`).
  Coverage measures `loopserve/`, `scripts/` and the model-free parts of `train/`; `train/common.py`,
  `train_lora.py` and `pipeline.py` need torch and are exercised by `--smoke` runs instead.
  Figures on 2026-11-25: total **98.7%**; `llm.py`, `evaluation.py`, `build_db.py`, `sample_candidates.py`,
  `mlflow_log.py` at 100%; lowest is `scoring.py` at 87%. On 2026-12-04, after Phase 2: 358 default tests,
  **98.9%**; the four pipeline scripts are at 100%.
- **Findings from the testing pass** (all fixed, each with a regression test):
  - the guard let table-valued functions such as `pragma_table_info(...)` past the table allowlist
    (the authorizer still blocked them);
  - ~50 nested calls (a 0.5B-model repetition loop) made the sqlglot parser raise `RecursionError`,
    returning a bare HTTP 500. Found by the integration suite against the real model;
  - whitespace-only questions reached the model as an empty prompt;
  - adapter versions were named in local time, not UTC.
- **Unit tests use no real secrets and no network.** External services are faked, and the model is `FakeLLMClient`.

---

## 10. Demo script

The full runbook (preparation, timings, fallbacks, recording, viva questions) is [DEMO.md](DEMO.md).

1. **Code change:** edit the release note in `loopserve/static/index.html` and push. Then:
   - The Jenkins run goes green.
   - A new tag appears on Docker Hub.
   - A bot commit lands in `deploy/`.
   - Argo CD syncs and the canary progresses.
   - A browser refresh shows the new note and revision.
2. **Logs:** Kibana dashboard filtered by the new `revision`; follow one `request_id`.
3. **Bad release:** commit `app.faultErrorRate: "0.5"` in `deploy/env/local/values.yaml`. The golden
   Job sees ~50% model errors, the rollout aborts in under a minute, and users stay on stable. ✅
4. **Bad model:** deploy the degraded adapter (version + sha256). The golden Job scores it 0.533 < 0.6
   and the rollout aborts. ✅
5. **Good model:** deploy adapter `a20261128-2043`. Golden 0.967, SLOs pass, the rollout promotes. ✅
   (MLflow lineage: Phase 4.)
6. **Scale:** enable loadgen and watch the HPA go to 3 replicas in Grafana ("LoopServe" dashboard). ✅
   Compare versions side by side at `stable.` / `canary.loopserve.localhost` during a canary.
7. **Secrets and provisioning:** the Vault UI (http://127.0.0.1:8200) shows the two paths and policies;
   `docker exec loopserve-jenkins env` shows no tokens; `cd ansible && ansible-playbook site.yml --tags elk`
   rebuilds a layer, and a full run reports changed=0. ✅
8. **Lineage:** MLflow (http://localhost:5000) compares the good and degraded runs side by side. ✅

---

## 11. Risks and mitigations

| Risk | Mitigation |
|---|---|
| RAM exhaustion on a 15 GB laptop | Budgets in §6.7; ES heap 1 GB; HPA max 3; training never runs alongside the full stack; Alertmanager off |
| Webhook can't reach the laptop | ngrok tunnel on a fixed free domain; fallback: Jenkins SCM polling every 2 min |
| Public tunnel exposes Jenkins | ngrok traffic policy forwards only `POST /github-webhook/`; deliveries must carry a valid HMAC signature |
| Upstream component retired | ingress-nginx was archived in March 2026; replaced by Traefik before anything depended on it |
| Port clashes with other projects on the laptop | Jenkins on 8085, ingress on 8088/8443, all bound to 127.0.0.1 |
| Canary analysis flaps on low traffic | No traffic counts as passing; the golden Job sends its own traffic and must be answered by the canary revision; SLOs are judged at 50% on weighted traffic, with loadgen during demos |
| Cold model skews latency | The API warms every llama-server slot before `/readyz` passes |
| CPU contention on one node during scale-up | Seen: two 10–14 s requests while new pods warmed up. HPA max 3, SLO failureLimit 1; a multi-node cluster would remove it |
| Fine-tuned adapter doesn't beat the base | Offline gate blocks it; the canary blocks what slips through; base remains champion |
| Benchmark contamination (Spider/BIRD may be in Qwen's pre-training data) | Compare base vs fine-tuned on identical data; state the caveat next to every number |
| Benchmark gate flaps from noise | Paired comparison on the same examples, greedy decoding, 2-point tolerance |
| GGUF adapter incompatible with the server | Converter pinned to the server build (`b12627`); verified early (smoke adapter loads and serves) |
| CI ↔ GitOps loop | Bot author + `[skip ci]` + path filter (D1) |
| Secrets leak to Git | Vault + gitignored `.env` and `.vault/`; tests check the ignore rules and that Ansible tasks touching secrets set `no_log` |
| Vault sealed after a restart | Jenkins can't start until it's unsealed; `ansible-playbook site.yml --tags vault,jenkins,artifacts` unseals and restarts them |
| RAM exhaustion (happened 2026-12-10) | Pause ELK or close desktop apps; MLflow's job runner off; preflight warns below 4 GB free |
