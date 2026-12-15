# LoopServe: a plain-language guide to the project

This guide explains what LoopServe is, how it was built and what each folder and file does.
[DESIGN.md](DESIGN.md) is the formal design. Read this guide first.

---

## 1. What the project is

LoopServe has two parts.

**Part 1: the product, a text-to-SQL web app.**
You type a question in English, such as *"Which department has the most students?"*.
A small AI model (**Qwen2.5-Coder-0.5B**) turns it into an SQL query. LoopServe checks that the
query is safe, runs it on a small university database (SQLite) and shows you the rows.

**Part 2: the delivery loop around the product. This is what the course grades.**
Every change reaches the running app automatically: a code change now, and later a new
fine-tuned version of the model. The path is:

```
git push → GitHub webhook → Jenkins (test, build image) → Docker Hub
        → bot commit in deploy/ → Argo CD → Kubernetes canary → automatic rollback if bad
```

Logs go to ELK (Kibana) and metrics go to Prometheus (Grafana). Each request is tagged with the
version that served it.

**Status in one line:** Part 1 is finished and well tested, and the fine-tuned model (97.1%) now
serves production. Part 2 works end to end: a push is tested, built, released through a canary and
rolled back automatically if it's bad (Phases 2–3). One Ansible command builds the whole platform,
secrets live in Vault, and MLflow records how each model was made (Phase 4). Not done: the Spider/BIRD
benchmarks.

---

## 2. Where and how it was built

- **Where:** everything runs on one laptop (Ubuntu, RTX 4070 8 GB, 15 GB RAM). There is no
  cloud. The "cluster" is kind: Kubernetes running inside a Docker container on the laptop. The
  code is in one GitHub repo (`chandrahas121/SPE_Project`); images go to Docker Hub (`codetuscan/loopserve-api`).
- **Language and tools:** Python 3.12, FastAPI (web API), sqlglot (SQL parser), SQLite (database),
  llama.cpp (runs the AI model on the CPU), Docker and Docker Compose, pytest (tests),
  and PyTorch with PEFT/LoRA (training, in a separate image). For the platform: Jenkins, kind,
  Helm, Argo CD, Traefik, Prometheus + Grafana, Elasticsearch + Kibana + Filebeat, Trivy and ngrok.
- **How:** in phases, with small commits (`feat`, `fix`, `test`, `docs` and so on). The order was:

| Phase | What was built | Commits (oldest first) |
|---|---|---|
| 0 | Project setup → settings and schema → database → SQL safety → model client → dataset → API, metrics, logs and UI → evaluation → Dockerfile and Compose | `chore: set up project` … `build: add Dockerfile and Compose stack` |
| 1 | Training pipeline (rejection sampling + LoRA → gate → GGUF), smoke-tested on CPU and GPU; baseline measured | `feat(train): add the training pipeline` |
| 1.5 | Moved to Ubuntu. Testing pass: fuzz, security, contract, regeneration and integration tests; 95% coverage floor. The pass found and fixed 4 real bugs | `test(...)`, `fix(safety)`, `fix(api)`, `fix(train)` |
| Nov 29 | First real adapters trained on the GPU: a good one (97.1%) and a deliberately bad one for the rollback demo | `fix(train): use batch size 2 …`, `docs: add results from the first trained adapters` |
| 2 | kind + Traefik → Helm chart → Jenkins with JCasC + ngrok → Jenkinsfile and its helper scripts → Argo CD → first pipeline runs → Prometheus/Grafana → ELK + Kibana dashboard | `build(k8s): …` … `feat(elk): add the LoopServe Kibana dashboard as code` |
| 4 | Ansible roles for every layer → Vault (Jenkins via AppRole, pods via the injector, token-gated artifact server) → MLflow with both trained runs | `feat(ansible): …`, `feat(vault): …`, `feat(mlflow): …` |
| 3 | Argo Rollouts + metrics-server → adapter file server → evaluation checks which revision answered → model warm-up → canary chart (golden + SLO analysis, HPA, Grafana dashboard) → Jenkins verifies the stable host → serve the fine-tuned adapter | `build(k8s): add Argo Rollouts …` … `deploy: serve the fine-tuned adapter …` |

Run `git log --oneline` to see every commit in order. Commits by `loopserve-bot` are Jenkins'
deploy commits.

---

## 3. What happens when you ask a question

This is the core of the product. Follow it once and the rest of the code makes sense.

```
Browser (static/index.html + app.js)
   │  POST /api/query {"question": "..."}
   ▼
api.py ── checks the question (3–500 chars, whitespace trimmed)
   │
   ├─► llm.py ── sends the prompt from prompts.py to llama-server (the model) over HTTP
   │             The prompt = the schema + rules + your question. Temperature 0, so answers repeat.
   ◄── raw text back, e.g. "Here is the query: ```sql SELECT ... ```"
   │
   ├─► prompts.extract_sql() ── pulls out just the SQL
   ├─► sql_guard.validate_sql() ── LAYER 1: parses the SQL into a tree, rejects writes,
   │                               unknown tables or columns, PRAGMA, sqlite_* tables, ...
   │      rejected → status "invalid_sql" or "unsafe_sql", and the query is NEVER run
   ├─► executor.execute_readonly() ── LAYERS 2–4: read-only file, SQLite authorizer,
   │                                  2 s timeout, 200-row cap
   │      (optional SELF_REPAIR: if it failed, show the model its error and try once more)
   ▼
JSON response: status, sql, columns, rows, timings, served_by (version info)
   + one JSON log line (logging_utils.py) + Prometheus metrics (metrics.py)
```

Possible `status` values: `ok`, `invalid_sql`, `unsafe_sql`, `execution_error`, `timeout`,
`model_error`. Only `model_error` returns an HTTP error (503). The others return HTTP 200, because
the service worked and only the model's SQL was bad.

**Why four safety layers?** An AI model can always write `DROP TABLE students`. If the
guard has a bug, the read-only connection still blocks the write. If that fails too, the
authorizer blocks it. The tests check each layer on its own.

---

## 3b. What happens when you push a change

This is the delivery loop (Phase 2). The step numbers match the stage names in the Jenkins UI.

```
You: git push to main
   │
   ▼  GitHub sends a signed webhook → ngrok tunnel (only /github-webhook/ is public) → Jenkins
Jenkins (localhost:8085), running the Jenkinsfile:
   1 Guard   scripts/ci_guard.py: skip if loopserve-bot made the commit, its subject line has the
             skip marker, or only deploy/ or docs/ changed. This stops Jenkins triggering itself
   2 Test    docker build --target test: ruff + 358 tests + 95% coverage floor
   3 Build   docker build --target runtime, tagged codetuscan/loopserve-api:<short sha>
   4 Scan    Trivy: list HIGH/CRITICAL vulnerabilities, fail on fixable CRITICAL ones
   5 Push    image → Docker Hub
   6 Deploy  scripts/bump_image_tag.py changes ONE line, image.tag in deploy/env/local/values.yaml,
             and loopserve-bot commits and pushes it to GitHub
   │
   ▼  Argo CD (inside kind) checks GitHub every 60 s, sees the new tag, updates the Rollout
Argo Rollouts: starts a canary pod next to the stable one (init container verifies model + adapter
            checksums; the API warms the model before it reports ready), then:
            20% of users → canary   + a Job asks it the 30 golden questions (accuracy ≥ 0.6, no errors)
            50% of users → canary   + Prometheus checks its error ratio and p95 latency
            100%                    the canary becomes the new stable version
            Any failed check → abort: all users go back to the old version automatically
   │
   ▼
Jenkins 7 Verify  scripts/verify_deploy.py: polls http://stable.loopserve.localhost/api/version until
                  it reports the new version (i.e. it was promoted), then asks one question
You: refresh http://loopserve.localhost:8088 → the change is there
```

Jenkins never touches the cluster directly. It only changes Git, and Argo CD makes the cluster
match Git. That is what "GitOps" means. Meanwhile:
- every request writes a JSON log line → Filebeat → Elasticsearch → the **Kibana** dashboard;
- Prometheus scrapes `/metrics` → **Grafana**.

Both are labelled with the version and revision, so you can see which release served each request.

---

## 4. Folder by folder

### 📁 Repo root: configuration and build files

| File | What it does |
|---|---|
| [README.md](../README.md) | Short overview, status table, quick-start commands |
| **[Jenkinsfile](../Jenkinsfile)** | **The CI/CD pipeline** in §3b: Guard → Test → Build → Scan → Push → Deploy (GitOps) → Verify. The real logic is in the `scripts/` helpers, so it can be unit-tested |
| **[Dockerfile](../Dockerfile)** | **Multi-stage image.** `base` installs the dependencies. `test` copies everything and **runs ruff + pytest + a 95% coverage check during the build**, so a failing test fails the build. `runtime` is the slim image that serves the app (non-root user, health check, uvicorn on port 8000) |
| **[docker-compose.yml](../docker-compose.yml)** | Local stack with 3 services: `model-download` (fetches the 530 MB model once and checks its sha256), `llm` (llama-server, pinned to build `b12627`, host port 8081) and `api` (our app, port 8000) |
| [docker-compose.adapter.yml](../docker-compose.adapter.yml) | Overlay that adds `--lora adapter.gguf` to llama-server, to serve a fine-tuned model |
| [pyproject.toml](../pyproject.toml) | pytest settings (skips `integration`, `slow` and `e2e` tests by default), ruff lint rules, coverage settings |
| [requirements.txt](../requirements.txt) / [requirements-dev.txt](../requirements-dev.txt) | Exact pinned versions: serving dependencies, then test tools |
| [.gitignore](../.gitignore) / [.dockerignore](../.dockerignore) | Keep model weights, adapters, `reports/`, `.env`, secrets and PDFs out of Git and out of images |
| [.gitattributes](../.gitattributes) | Forces LF line endings on data files. The manifest hashes their bytes, so CRLF would break the hashes |

### 📁 `loopserve/`: the application (the main code)

| File | What it does |
|---|---|
| **[api.py](../loopserve/api.py)** | **The heart.** `create_app()` builds the FastAPI app. It has the endpoints `/` (UI), `/healthz`, `/readyz`, `/metrics`, `/api/version` and **`POST /api/query`**, which runs the whole pipeline in §3. It also adds version headers to every response, has demo-only fault injection (`FAULT_ERROR_RATE`), and writes one log line plus metrics per request |
| **[sql_guard.py](../loopserve/sql_guard.py)** | **Safety layer 1.** Parses the SQL with sqlglot and walks the tree. It allows only one SELECT on known tables and columns. Writes, multiple statements, `sqlite_*` tables, `pragma_*` functions, `load_extension` and similar are rejected. It "fails closed": any unexpected error means reject |
| **[executor.py](../loopserve/executor.py)** | **Safety layers 2–4.** Opens SQLite read-only (`mode=ro` + `query_only`), sets an authorizer callback that allows only reads, stops queries after the timeout and caps the rows |
| [schema.py](../loopserve/schema.py) | **Single source of truth** for the database tables (DDL). The DB builder, the guard's allowlist and the model prompt all come from it. Its hash is the "schema version" |
| [prompts.py](../loopserve/prompts.py) | Builds the chat prompt (schema in the system message, so llama.cpp can cache it) and `extract_sql()`, which cleans the model output. **Training uses the same file**, so the model is trained on exactly the prompt it is served |
| [llm.py](../loopserve/llm.py) | `LlamaServerClient` talks to llama-server's OpenAI-style API. `FakeLLMClient` returns canned SQL, so tests need no real model |
| [config.py](../loopserve/config.py) | All settings come from environment variables (`DB_PATH`, `LLM_URL`, `APP_VERSION`, `ADAPTER_VERSION`, `REVISION`, ...). The same image runs everywhere with different env vars |
| [scoring.py](../loopserve/scoring.py) | Decides whether an answer is *correct*: it compares the result rows with the gold rows (order only matters with ORDER BY, floats are rounded, column order is ignored). This is "execution accuracy" |
| **[evaluation.py](../loopserve/evaluation.py)** | **Measures model quality.** Runs a dataset split against the API or the model and reports accuracy, invalid rate and latency. It can act as a **gate**: exit code 1 if a threshold fails. It will be reused by training, Jenkins and the canary check |
| [metrics.py](../loopserve/metrics.py) | Prometheus counters and histograms (requests by status, latencies, self-repairs), all labelled with `app_version`, `adapter_version` and `revision` |
| [logging_utils.py](../loopserve/logging_utils.py) | Writes logs as one JSON object per line, ready for Filebeat → Elasticsearch → Kibana |
| `static/` ([index.html](../loopserve/static/index.html), [app.js](../loopserve/static/app.js), [style.css](../loopserve/static/style.css)) | The web page. It shows the version info at the top and has a **release-note line**. Changing that line and pushing is the planned demo of "a browser refresh shows the change" |

### 📁 `scripts/`: data generators and pipeline helpers

| File | What it does |
|---|---|
| **[build_db.py](../scripts/build_db.py)** | Builds `data/university.db` from a fixed random seed (816), so the same rows come out every time. 5 tables: departments (8), instructors (42), students (420), courses (46), enrollments (2,042) |
| **[make_dataset.py](../scripts/make_dataset.py)** | Builds the question→SQL dataset from **52 templates** (e.g. "How many students enrolled in {year}?"). It runs each gold SQL to check it, then splits the data into train/dev/test/golden **without leakage**: paraphrases of one question stay in the same split, and 5 templates appear *only* in test to measure generalisation. Writes `manifest.json` with hashes |
| **[ci_guard.py](../scripts/ci_guard.py)** | Jenkins' **Guard** stage: decides "build" or "skip" for a push (rules in §3b) |
| [bump_image_tag.py](../scripts/bump_image_tag.py) | Jenkins' **Deploy** stage: changes the one `image.tag` line in the values file and rejects anything that isn't a valid Docker tag |
| [verify_deploy.py](../scripts/verify_deploy.py) | Jenkins' **Verify** stage: waits until the cluster serves the new version, then sends a smoke query |
| [kibana_dashboard.py](../scripts/kibana_dashboard.py) | Generates the Kibana dashboard file (**dashboard as code**). Run it after editing the panels |
| [grafana_dashboard.py](../scripts/grafana_dashboard.py) | Generates the Grafana dashboard that ships with the chart; its SLO lines come from the chart values |

The four helpers use only the standard library, because they run inside the Jenkins container.

### 📁 `data/`: generated data (committed)

| File | What it is |
|---|---|
| `university.db` | The SQLite database the app queries |
| `splits/train.jsonl` (349) | Training questions with their gold SQL |
| `splits/dev.jsonl` (23) | Small check set |
| `splits/test.jsonl` (70) | Held-out test set, 21 of them from unseen templates. All accuracy numbers come from this set |
| `splits/golden.jsonl` (30) | A subset of test, for the fast quality check during a canary rollout |
| `manifest.json` | sha256 of every file plus the schema version. Tests fail if anything changes unexpectedly |

One line of `test.jsonl` looks like this:
`{"question": "What is the mean student GPA?", "sql": "SELECT AVG(gpa) FROM students", "category": "aggregate", "unseen_template": false, ...}`

### 📁 `train/`: making the model better (MLOps part)

The idea: let the model try each training question 8 times, **keep only the attempts whose
result matches the correct answer**, fine-tune on those with LoRA, then accept the new model
only if it scores well on the test set.

| File | What it does |
|---|---|
| **[pipeline.py](../train/pipeline.py)** | **Runs everything in order:** record provenance (git SHA, data hashes) → rejection sampling → build the training set → LoRA training → evaluate champion vs candidate → **gate** → export to GGUF → MLflow. Exit code 0 = gate passed, 2 = failed. `--smoke` = tiny test run; `--degrade 0.6` = deliberately bad model for the rollback demo |
| [sample_candidates.py](../train/sample_candidates.py) | Rejection sampling and verification (`verify()` runs the SQL and compares results), building the SFT rows, and `corrupt_labels()` for the degrade demo. Has no torch dependency, so CI can test it |
| [train_lora.py](../train/train_lora.py) | The LoRA fine-tune with Hugging Face + PEFT. Only the answer tokens count in the loss |
| [common.py](../train/common.py) | Loading the model and tokenizer, generating text, seeds, hashing, JSON helpers |
| [config.yaml](../train/config.yaml) | Every training setting: k=8 samples, LoRA r=16, 3 epochs, batch 2 × gradient accumulation 8 (batch 4 ran out of the 8 GB VRAM), **gate thresholds** (accuracy ≥ 0.60, ≤ 1 point worse than the champion, invalid ≤ 0.15) |
| [versioning.py](../train/versioning.py) | Adapter names such as `a20261125-1430`, in UTC |
| [mlflow_log.py](../train/mlflow_log.py) | Sends the run's parameters, metrics and files to MLflow (when a server exists) |
| [Dockerfile](../train/Dockerfile) | Training image: torch with CUDA + llama.cpp source at the **same build `b12627`** as the server, so exported adapters load |
| [README.md](../train/README.md) | How to build, run, serve and evaluate an adapter |

### 📁 `deploy/`: what runs in Kubernetes (the only folder Argo CD watches)

| File | What it does |
|---|---|
| **[charts/loopserve/](../deploy/charts/loopserve/)** | **Helm chart** for the app. `templates/rollout.yaml` is the pod and its **canary steps**: an init container downloads the model (and adapter) and checks their sha256, then `api` (our image) and `llm` (llama-server) run side by side. `analysis.yaml` holds the two checks a canary must pass (golden-question Job, Prometheus SLOs). `routing.yaml` splits traffic with Traefik. Also Services, an HPA, an optional load generator, a PVC that caches the model, a ServiceMonitor, and the Grafana dashboard |
| **[env/local/values.yaml](../deploy/env/local/values.yaml)** | **The file that says what runs.** The image tag (Jenkins bumps it) and the adapter version + sha256 (you change it to ship a new model) |
| [argocd/loopserve.yaml](../deploy/argocd/loopserve.yaml) | The Argo CD Application: "render the chart with that values file from `main`, keep the cluster equal to it, undo manual changes" |

### 📁 `infra/`: the platform around the app

| File | What it does |
|---|---|
| **[README.md](../infra/README.md)** | **Runbook:** the commands to bring everything up in order, every URL and login, stopping and starting, troubleshooting |
| [kind/cluster.yaml](../infra/kind/cluster.yaml) | The one-node Kubernetes cluster. The node's ports 80/443 appear on the laptop as 8088/8443, because 80 is taken by another project |
| [platform/](../infra/platform/) | Helm settings for Traefik (ingress), Argo CD and Prometheus/Grafana, trimmed to fit 15 GB of RAM |
| **[jenkins/](../infra/jenkins/)** | Jenkins as code: `Dockerfile` (Jenkins + Docker CLI + 76 pinned plugins), `casc.yaml` (users, credentials and the pipeline job, all from YAML), `docker-compose.yml` (Jenkins on 8085 + the ngrok tunnel), `ngrok-policy.yml` (only the webhook path is public) |
| **[elk/](../infra/elk/)** | `docker-compose.yml` (Elasticsearch + Kibana, plus a one-shot job that imports the dashboard), `filebeat.yaml` (the log shipper running in kind), `kibana/loopserve-dashboard.ndjson` (generated dashboard) |
| [artifacts/](../infra/artifacts/) | A read-only file server for the trained adapters; pods download with a token from Vault and check the checksum |
| **[vault/](../infra/vault/)** | **Vault**: the server, two read-only policies (Jenkins, pods), and the account Vault uses to check pod identities |
| [mlflow/](../infra/mlflow/) | **MLflow** server plus a job that records the finished training runs |

### 📁 `ansible/`: the whole platform in one command

| File | What it does |
|---|---|
| **[site.yml](../ansible/site.yml)** | The playbook: runs the roles in order. `ansible-playbook site.yml` builds everything; `--tags elk` just one layer. Running it again changes nothing (idempotent) |
| [group_vars/all.yml](../ansible/group_vars/all.yml) | Chart versions, values files, the secrets `.env` must have |
| [roles/](../ansible/roles/) | One role per layer: preflight, kind_cluster, vault, traefik, monitoring, argo_rollouts, metrics_server, artifacts, argocd, jenkins, elk, mlflow, plus a shared helm_release |
| **[roles/vault/](../ansible/roles/vault/tasks/main.yml)** | Starts Vault, initialises and unseals it, sets up the secrets, policies, Jenkins' AppRole and Kubernetes auth for pods |

Secrets: the Docker Hub token, GitHub token and passwords live in **Vault**. Jenkins logs in to Vault
with an AppRole and reads them at start; pods get the artifact server's token from Vault's injector.
The gitignored `.env` only seeds Vault the first time and holds Jenkins' Vault login. Vault's unseal key
is in the gitignored `.vault/` folder. Nothing secret is committed.

### 📁 `tests/`: proof that it works (404 default tests + 32 integration, 99% coverage)

| File | What it checks |
|---|---|
| [test_sql_guard.py](../tests/test_sql_guard.py) | Tables of SQL the guard must accept or reject |
| [test_executor.py](../tests/test_executor.py) | Read-only execution, timeouts, row caps; writes are blocked even *without* the guard |
| **[test_security.py](../tests/test_security.py)** | **Red-team suite.** It assumes a fully compromised model that sends attack SQL (stacked queries, `ATTACH`, `sqlite_master`, blob bombs, runaway CTEs) through the full API. Nothing may run, and the DB file must be byte-identical afterwards |
| [test_fuzz.py](../tests/test_fuzz.py) | Hypothesis generates random or mutated SQL. The guard never crashes, and nothing it accepts changes the DB |
| [test_api.py](../tests/test_api.py) | Every endpoint and status path, headers, metrics, fault injection |
| [test_contract.py](../tests/test_contract.py) + `snapshots/openapi.json` | The API's shape is frozen. An accidental change fails the test |
| [test_llm.py](../tests/test_llm.py) | The llama-server client against a fake HTTP transport (timeouts, bad JSON) |
| [test_evaluation.py](../tests/test_evaluation.py), [test_evaluation_cli.py](../tests/test_evaluation_cli.py) | Scoring, report numbers, CLI flags and exit codes |
| [test_scoring_and_prompts.py](../tests/test_scoring_and_prompts.py) | Result comparison and SQL extraction |
| [test_dataset.py](../tests/test_dataset.py) | Hashes match the manifest, no leakage between splits, golden ⊂ test |
| [test_regeneration.py](../tests/test_regeneration.py) | Regenerating the DB and dataset in a temp folder gives **exactly** the committed files |
| [test_train_logic.py](../tests/test_train_logic.py) | Training logic that needs no GPU; gate thresholds stay consistent with the baseline |
| [integration/test_stack.py](../tests/integration/test_stack.py) | Against the **real** running Compose stack and model: readiness, golden accuracy ≥ 0.55, p95 < 3 s, attacks against the real model. Run with `pytest -m integration` |
| [test_chart.py](../tests/test_chart.py) | Renders the Helm chart and checks it: image tag from the values file, probes, version labels, locked-down container, same llama.cpp build and model checksum as Compose and training |
| [test_ci_scripts.py](../tests/test_ci_scripts.py) | The guard (against a real git repo), the tag bump, and the deploy check (against a fake server) |
| [test_ci_config.py](../tests/test_ci_config.py) | Names agree across files (credential ids, image name, the bumped values file vs the one Argo CD reads, kind node name), no secrets in JCasC, Jenkins and the tunnel locked down, no duplicate YAML keys |
| [test_kibana_dashboard.py](../tests/test_kibana_dashboard.py) | Every field the dashboard charts is one the API really logs; the committed dashboard file is up to date |
| [test_grafana_dashboard.py](../tests/test_grafana_dashboard.py) | Every metric the Grafana dashboard queries exists; its SLO lines match the canary thresholds |
| [test_ansible.py](../tests/test_ansible.py) | Roles exist and run in the right order, versions match the runbook, secrets are never logged, Vault policies are read-only, Jenkins gets no secret in its environment |
| [conftest.py](../tests/conftest.py) | Shared fixtures and the Hypothesis profiles |

### 📁 `docs/`

| File | What it is |
|---|---|
| **[DESIGN.md](DESIGN.md)** | The full plan: goals, the 15 key decisions and why, architecture diagrams, API spec, safety layers, Kubernetes, Jenkins, Vault and Ansible designs, budget, milestones, results, testing strategy, demo script, risks |
| PROJECT_GUIDE.md | This file |

### 📁 Not built (dropped or optional)

`Jenkinsfile.train` (training as a pipeline; dropped, the two trained adapters are used), MinIO
(dropped, its community images were discontinued; the artifact server does the job) and `benchmarks/`
(Spider and BIRD evaluation; optional, not done).

---

## 5. How the pieces fit together

- **One schema file, used everywhere.** `schema.py` feeds the DB builder, the guard, the prompt and the dataset.
- **One prompt file, used everywhere.** `prompts.py` is used by serving and by training, so a fine-tuned model sees the same format it was trained on.
- **One scorer, used everywhere.** `scoring.py` + `evaluation.py` measure quality for the baseline, the training gate, and (later) the canary check.
- **Version identity everywhere.** `app_version`, `adapter_version` and `revision` appear in every response header, log line and metric, so canary and stable versions can be compared side by side.
- **Reproducible.** Fixed seeds, pinned dependency versions, pinned llama.cpp build, and sha256 checks on the data and the model download.
- **Git is the source of truth for what runs.** Jenkins only builds images and commits a tag; Argo CD makes the cluster match `deploy/`. To roll back, revert the bot commit.
- **Everything is code.** Jenkins (JCasC), the cluster (kind config), the platform (Helm values) and the Kibana dashboard are files in the repo, checked by tests.

---

## 6. Results so far

The base model (no fine-tuning) on the 70 test questions, on CPU:

| Metric | Value |
|---|---|
| Execution accuracy | **62.9%** (65.3% on seen templates, 57.1% on unseen) |
| Invalid SQL | 15.7% |
| Unsafe SQL | 0% |
| Latency p50 / p95 | 548 ms / 998 ms |
| Weakest category | multi-join (0%) |

**Fine-tuned model (Nov 29).** The LoRA adapter `a20261128-2043`, trained on the laptop GPU in
about 7 minutes:

| Metric | Base | Fine-tuned |
|---|---|---|
| Execution accuracy (test) | 62.9% | **97.1%** |
| Unseen question types | 57.1% | **100%** |
| Invalid SQL | 15.7% | **0%** |

A deliberately broken adapter (60% wrong labels) was **rejected by the quality gate**. It's kept for
the Phase 3 rollback demo. In Phase 3 the canary stopped it automatically (below).

**Delivery pipeline (Dec 4).** A UI change went from `git push` to the browser in **2 min 37 s**:
358 tests passed, Trivy found 0 critical vulnerabilities, the image went to Docker Hub, the bot
committed the new tag, Argo CD rolled it out, and Jenkins verified it. Kibana and Prometheus show
every request with its version.

**Canary releases (Dec 8).** Every release now goes through Argo Rollouts:

| What was released | Golden check | Result |
|---|---|---|
| A broken release (half the requests fail) | 57% model errors | **stopped in 42 s**, users never saw it |
| The deliberately bad model | 0.533 < 0.6 | **stopped in 63 s** |
| The fine-tuned model | 0.967, latency fine | promoted in 4.5 min; it's what users get now |

The demos also caught real bugs in the canary itself: the golden check was grading the old pods, cold
model slots made latency look bad, and the first latency limit was too strict. All are fixed and tested.

---

## 7. Words you'll see

| Term | Meaning |
|---|---|
| **LoRA** | Fine-tuning that trains a small add-on (~18 MB) instead of the whole model |
| **GGUF** | The file format llama.cpp loads. Adapters are converted to it |
| **Rejection sampling** | Generate many answers and keep only the verified-correct ones as training data |
| **Gate** | An automatic pass/fail check. A new model or release is blocked if it scores below the thresholds |
| **Champion / candidate** | The model now in production / the new model trying to replace it |
| **Canary** | Send only part of the traffic (20%, then 50%) to the new version, check it, then promote it or roll back |
| **GitOps / Argo CD** | The cluster copies whatever is in `deploy/` in Git. To deploy, you commit |
| **JCasC** | Jenkins Configuration as Code: Jenkins set up from a YAML file, not by clicking |
| **kind** | "Kubernetes in Docker": a real Kubernetes cluster running inside one Docker container |
| **Helm chart** | A template for Kubernetes objects; the values file fills in the details (like the image tag) |
| **Traefik** | The ingress: the cluster's front door that routes `loopserve.localhost` to the app |
| **ngrok** | A tunnel that gives the laptop a public HTTPS address, so GitHub can reach Jenkins |
| **Filebeat** | Reads the containers' log files in the cluster and sends them to Elasticsearch |
| **Trivy** | Scans the Docker image for known security vulnerabilities |
| **Argo Rollouts** | Runs the canary: moves traffic step by step and rolls back if a check fails |
| **Golden questions** | 30 fixed test questions with known answers, asked to every new version before it gets more traffic |
| **SLO** | Service-level objective: a promise like "≤ 5% errors, 95% of answers within 5 s" |
| **HPA** | Horizontal Pod Autoscaler: adds pods when CPU is busy, removes them when it's quiet |
| **Ansible** | Runs a list of setup steps (roles) on a machine; running it again only fixes what's missing |
| **Vault** | A locked safe for secrets; each program gets its own key that opens only its own drawer |
| **AppRole / Kubernetes auth** | How a program proves who it is to Vault: Jenkins with an ID + secret, a pod with its service account |
| **MLflow** | A logbook of model training runs: settings, data versions, scores and the files produced |

---

## 8. What to do next

**Phases 2–4 are done and live.** What's left:
- **Phase 5 (done Dec 15):** the report is `docs/report/CodeBreakers.tex` (build the PDF from it and submit it on the
  LMS as `CodeBreakers`); the demo runbook is `docs/DEMO.md`; the whole pipeline was checked end to end.
- **Optional:** the Spider/BIRD benchmarks (big downloads, hours of CPU); a full teardown + rebuild
  with Ansible as a final proof (about 30 minutes of downtime).

**Before a demo:** close heavy desktop apps (the platform needs ~7 GB). After a laptop restart, Vault
starts sealed: `cd ansible && ansible-playbook site.yml` unseals it and brings everything else back.
