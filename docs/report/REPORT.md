---
title: "LoopServe: push-to-production delivery for a text-to-SQL LLM service"
subtitle: "CSE 816 Software Production Engineering · Capstone project report"
---

<div class="meta">

**Team:** Sunhith Reddy (GitHub `codetuscan`, [roll no.]) · Chandrahas (GitHub `chandrahas121`, [roll no.])\
**Repository:** <https://github.com/chandrahas121/SPE_Project> · **Track:** AI / LLMOps + MLOps\
**Runs on:** one laptop (kind cluster + Docker Compose); no paid cloud

</div>

## 1. The application

LoopServe answers questions about a university database in plain English. A user types "Which
students take more than three courses?"; a small language model (Qwen2.5-Coder 0.5B, served on CPU by
llama.cpp) writes the SQL; a safety layer parses it with sqlglot and rejects anything that is not a
single read-only `SELECT`; and the query runs against a read-only SQLite database with a time limit
and a row cap. The answer, the SQL and the timings come back to a small web UI.

The application is deliberately small. What we built around it is the point of the project: a
pipeline in which **one `git push` is tested, scanned, packaged, released as a canary, checked for
both speed and answer quality, and either promoted or rolled back automatically**, with every
request visible in metrics and logs. The language model makes that harder in a useful way: a
release can be up and fast but answer worse, so the release gate has to measure quality as well as
health.

## 2. Architecture

![LoopServe architecture. Everything runs on one laptop.](architecture.svg)

Three places run code. **Jenkins, Vault, Elasticsearch/Kibana, MLflow and the artifact server**
run as Docker Compose stacks on the host, joined to the kind cluster's Docker network so pods reach
them by name. **The kind cluster** runs the application and the delivery machinery: Argo CD,
Argo Rollouts, Traefik, Prometheus and Grafana, Filebeat, metrics-server and the Vault Agent
Injector. **Training** ran offline on the laptop GPU and produced the LoRA adapter the app serves.
GitHub reaches Jenkins through an ngrok tunnel that forwards only `POST /github-webhook/`, and
every delivery is HMAC-signed.

Each LoopServe pod has two containers: the FastAPI service (SQL guard, executor, metrics, JSON
logs) and a llama-server sidecar that holds the model. Two init containers run first. Vault's agent
writes the artifact token into the pod, and `fetch-model` uses it to download the adapter and check
its sha256 before the model starts.

## 3. Pipeline stages and tool choices

| Stage | Tool | Why this tool |
|---|---|---|
| Source control | Git + GitHub | Course default. Trunk-based on `main`, conventional commits; both members committed (§10). |
| CI | Jenkins 2.580.3, configured as code (JCasC, 77 pinned plugins) | Course default. JCasC means a rebuilt Jenkins comes back identical, with no setup wizard. |
| Build & containerize | Docker multi-stage build | The `test` stage runs ruff, 455 tests and a 95% coverage floor *inside the build*, so an image cannot exist for failing code. The runtime stage is slim and runs as non-root. |
| Security scan | Trivy 0.76 | Blocks the build on fixable CRITICAL CVEs and reports HIGH ones. |
| CD | Argo CD (GitOps) + Argo Rollouts | Git is the only source of truth for what runs. Rollouts gives canary releases with analysis and automatic rollback. |
| Orchestration | kind (Kubernetes 1.37), Helm chart, Traefik | kind runs real Kubernetes inside Docker on a laptop. We chose Traefik over ingress-nginx, which was retired in March 2026, and use its weighted routing for canaries. |
| Config mgmt / IaC | Ansible (12 roles), Helm, JCasC | One idempotent playbook builds the whole platform. Helm templates the app and pins every chart version. |
| Monitoring | Prometheus + Grafana; ELK (Elasticsearch, Filebeat, Kibana) | Metrics drive the release gate and the HPA. Logs give per-request debugging. Both dashboards are generated from code. |
| Secrets | HashiCorp Vault 2.2 | Jenkins and the pods each read only their own secret. |
| ML lifecycle | MLflow 3.18 | Records each adapter's parameters, metrics, source commit and files. |

### What one push does

1. **GitHub webhook → Jenkins.** A guard stage skips the bot's own commits, commits marked
   `[skip ci]`, and pushes that change only docs or `deploy/`, so the GitOps loop cannot trigger
   itself.
2. **Test → build → scan → push.** Lint, 455 tests and the coverage floor run in the Docker
   `test` stage. The runtime image is built, scanned by Trivy, and pushed to Docker Hub as
   `codetuscan/loopserve-api:<commit>`.
3. **GitOps commit.** A `loopserve-bot` commit bumps the image tag in `deploy/env/local/values.yaml`.
   Jenkins reads its Docker Hub and GitHub credentials from Vault, not from its environment.
4. **Argo CD syncs and Argo Rollouts runs a canary.** It sends 20% of traffic to the new version,
   then runs a golden-question Job against it. Next it moves to 50%, pauses for 60 s, and checks
   Prometheus SLOs. Only then does it promote to 100%. If any check fails, the rollout aborts and
   traffic returns to the stable version.
5. **Jenkins verifies.** It polls the stable host until it reports the new version, then sends a
   smoke query. The build goes green only when the change is live for every user.

Measured on the laptop, a push is tested, scanned and on Docker Hub in about 1.5 minutes. The canary
then takes 4.5–5 minutes to promote. A refresh of `loopserve.localhost:8088` shows the new release
note and revision. A failing canary aborts in under 1.5 minutes, and stable users never see it.

## 4. Cutting-edge extensions

**GitOps with a canary that checks answer quality (Argo CD + Argo Rollouts).** Standard canaries
watch error rates and latency. A model release can pass both and still answer worse, so ours also
runs a *golden-question* AnalysisRun. A Kubernetes Job sends 30 known questions to the canary and
fails below 60% execution accuracy. We found that the Job was grading the stable pods: Rollouts
points the canary Service at new pods only once they are ready, and the Job had started before
that. The Job now waits for the canary's revision, and it fails if any answer comes from another
revision. A second AnalysisRun checks Prometheus SLOs (model-error ratio ≤ 5%, p95 latency < 5 s)
on weighted traffic. That check needs real traffic: with no requests it passes by default, so
demos run the in-cluster load generator.

| Release tested through the canary | Golden accuracy | Outcome |
|---|---|---|
| Good code release (base model) | 0.667 | promoted in 4 min 53 s |
| Faulty release (50% injected model errors) | 0.300 | **aborted in 42 s**, users stayed on stable |
| Deliberately degraded adapter (60% wrong labels) | 0.533 | **aborted in 63 s** |
| Fine-tuned adapter `a20261128-2043` | 0.967 | promoted in 4 min 28 s; now production |

**Secrets in HashiCorp Vault.** Vault runs in server mode with KV v2.

- **Jenkins** logs in with AppRole through the JCasC Vault plugin, and its container environment
  holds no tokens. Its policy allows reading one path, and it was refused when it tried to read
  the pods' secret or to write anything.
- **Pods** authenticate with their Kubernetes service account. The Agent Injector writes the
  artifact-server token into a shared volume, and the artifact server rejects any download that
  doesn't carry that token (401).

**MLOps lineage (MLflow).** The training pipeline uses rejection sampling: the model writes eight
candidate queries per training question, and only those whose results match the gold answer are
kept. It then fine-tunes a LoRA adapter on them, gates it offline, and exports it to GGUF. MLflow
records both training runs with their parameters, scores, gate result, source commit and files, so
the adapter in production can be traced back to the data and code that made it.

| Served on CPU, held-out test set (n = 70) | Base model | + LoRA adapter |
|---|---|---|
| Execution accuracy | 62.9% | **97.1%** |
| Question types never seen in training (n = 21) | 57.1% | **100%** |
| Invalid SQL | 15.7% | **0%** |
| p95 latency | 591 ms | 597 ms |

**DevSecOps.** Trivy gates the image. The SQL guard is tested with property-based fuzzing
(Hypothesis) and an attack suite of injection, `sqlite_master` probes and write attempts, run through
the API. Model-written `DELETE` statements show up in Kibana as `unsafe_sql` and are never executed.

## 5. Observability

- **Metrics.** Every response, metric and log line carries `app_version`, `adapter_version` and
  `revision`, so stable and canary can be compared side by side. Prometheus scrapes both
  containers through a ServiceMonitor. Grafana's "LoopServe" dashboard shows request rate by
  status, p50/p95 latency by revision, the model-error ratio against its SLO, and HPA replicas. Both
  canary gates and the HPA read these same numbers.
- **Logs.** The API writes one JSON line per request. Filebeat (a DaemonSet) decodes it and ships it to
  Elasticsearch. A Kibana dashboard shows statuses, unsafe attempts and latency by version, and any
  `request_id` can be followed from UI to SQL.
- **Scaling.** An HPA (CPU 70%, 1–3 replicas) scales the Rollout. With the load generator on, it went
  from 1 to 3 pods.

The Grafana and Kibana dashboards are generated by tested Python, not clicked together, so they are
versioned with the code.

## 6. Configuration management and IaC

`ansible-playbook ansible/site.yml` builds the whole platform with 12 tagged roles plus a shared
`helm_release` role, in dependency order:

- preflight: tools, secrets, free RAM
- kind, Vault, Traefik, monitoring, Argo Rollouts, metrics-server, artifacts, Argo CD, Jenkins, ELK, MLflow

The playbook is idempotent. A run against the live platform reported `ok=63 changed=0`, and
`--tags elk,artifacts` rebuilt layers we had deleted. Chart versions are pinned in `group_vars`. Vault
is initialised once; the unseal key is saved to a mode-600 file, and every task that touches a secret
is `no_log` (a test enforces this). The app itself is one Helm chart. Its environment values live in
`deploy/`, the only directory Argo CD watches.

## 7. Testing

The suite has 455 tests at seven levels: unit, fuzz, security, API contract (OpenAPI snapshot),
Helm chart rendering, pipeline scripts, and Ansible/dashboard structure. Another 32 integration tests
run against the real model. Coverage is 99%, with a 95% floor enforced in the image build. Pipeline
logic lives in small, tested Python scripts (`ci_guard.py`, `bump_image_tag.py`, `verify_deploy.py`),
not inside the Jenkinsfile. Config files are checked for duplicate YAML keys, which would otherwise
silently drop settings.

## 8. Challenges and what we learned

- **A gate that measured the wrong thing.** The golden Job passed a release that failed half its
  requests, because it was answered by the stable pods (§4). Lesson: a check should prove *what* it
  checked. Every response now names the revision that served it.
- **Cold-start latency.** The first request on each llama-server slot took 5–8 s and broke the p95
  SLO. The API now warms every slot in parallel before `/readyz` passes.
- **SLOs need calibrating under real load.** A p95 < 3 s target came from one idle pod. Under
  canary and load-generator traffic, good releases measured 2.7–3.5 s, so we set p95 < 5 s and run
  that check on weighted traffic.
- **The GitOps loop triggering itself.** The guard skipped any commit mentioning `[skip ci]` in its
  body, so a commit that described the convention skipped its own build. Now only the subject line
  counts.
- **Memory on one laptop.** Grafana 13 was OOM-killed at 256 Mi and Kibana 9.5 ran out of heap at
  600 MB. MLflow 3's background job runner used 1.85 GB until we disabled it (now 0.45 GB). With the
  full platform plus desktop apps open, the laptop ran out of RAM and pods restarted for an hour.
  Pausing ELK recovered it within minutes. We measured and documented a budget for every component.
- **Tooling churn.** ingress-nginx was retired (we used Traefik). MinIO stopped publishing
  community images, so a token-protected nginx artifact server holds the adapters instead.

## 9. Verified end to end (15 December 2026)

After a cold start of the whole platform with one `ansible-playbook site.yml`, we pushed a UI change
and watched it go through.

- **Push to live.** The GitHub webhook started Jenkins build 17 within 8 s, and every stage passed:
  455 tests, Trivy found 0 CRITICAL, and the image was pushed. The bot's deploy commit synced, and the
  golden Job scored the canary 1.0, with all 30 answers coming from the canary revision. Jenkins
  confirmed the new version on the stable host. Push to live for every user took **5 min 7 s**.
- **Rollback.** A release with 50% injected model errors scored 0.4 on the golden Job. The rollout
  **aborted 42 s** after it was applied, and every user request stayed on the previous version.
- **Scaling.** The golden Job's burst pushed CPU to 103% of the 70% target, and the HPA scaled from 1
  to 3 pods.

<div class="shots">

![Jenkins build 17: every stage green, started by the GitHub push.](screenshots/jenkins.jpg)

![Argo Rollouts: the canary steps, with the new revision promoted.](screenshots/rollouts.jpg)

![Grafana: traffic and p95 latency by version. The error spike is the injected bad release.](screenshots/grafana.jpg)

![Kibana: requests by status and by version and revision; unsafe SQL blocked.](screenshots/kibana.jpg)

</div>

## 10. Running it, and minimum specs

**Minimum specs:**

- 4 CPU cores, since the model runs on CPU.
- 16 GB of RAM, with about 8 GB free for the stack. Measured use is the kind cluster with one app
  pod ~3.2 GB, ELK ~2.0 GB, Jenkins ~0.6 GB, MLflow ~0.45 GB, and Vault, ngrok and the artifact
  server ~0.1 GB together.
- About 25 GB of free disk.
- Linux with Docker Engine, kind, kubectl, Helm and Ansible.

A GPU is needed only to retrain; serving does not use one. Setup is to fill in `.env` and run
`cd ansible && ansible-playbook site.yml`. The runbook (`infra/README.md`) lists URLs and logins.

**Contributions.** Chandrahas built the application and the ML side:

- data and schema
- SQL safety
- API, evaluation and training pipeline
- the testing pass (fuzz, security, contract and integration suites)

Sunhith built the delivery platform:

- Jenkins, Docker Hub and GitOps
- kind, Helm, Argo CD and Rollouts canaries
- Prometheus/Grafana and ELK
- Ansible, Vault and MLflow

A signed contribution statement is submitted separately.

**Not done:** we did not score the model on the Spider and BIRD public benchmarks. Our accuracy
figures come from a synthetic dataset with the same schema as the training data, so they
overstate how well the model would do on unfamiliar databases.
