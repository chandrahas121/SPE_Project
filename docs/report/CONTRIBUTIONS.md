---
title: "Individual contribution statement"
subtitle: "CSE 816 Software Production Engineering · Capstone project: LoopServe"
---

<div class="meta">

**Repository:** <https://github.com/chandrahas121/SPE_Project>

</div>

This statement lists what each team member built. The Git history of the repository
backs every line: each member's commits are under their own GitHub account.

## Chandrahas (GitHub `chandrahas121`, [roll no.])

**The application and the ML side** (Phases 0–1.5, 34 commits):

- Project setup, settings, the university schema and the deterministic SQLite database.
- The SQL safety layer: the sqlglot guard and the read-only executor (SQLite authorizer, time limit, row cap).
- The model client, prompts, SQL extraction and scoring; the FastAPI service with metrics, JSON logs and the web UI.
- The text-to-SQL dataset generator, the evaluation harness and the offline quality gate.
- The training pipeline (rejection sampling → LoRA → gate → GGUF), the training image, and the two trained adapters.
- The testing pass: fuzz, security, API-contract, regeneration and integration suites; the 95% coverage floor in the Docker build.
- The Dockerfile and Docker Compose stack; README and design document.

## Sunhith Reddy (GitHub `codetuscan`, [roll no.])

**The delivery platform** (Phases 2–4, 33 commits):

- CI/CD: the Jenkinsfile, Jenkins configured as code with pinned plugins, the ngrok webhook tunnel, Trivy scanning, Docker Hub publishing, and the tested pipeline scripts (build guard, GitOps tag bump, deploy check).
- Kubernetes: the kind cluster, Traefik ingress, the Helm chart, Argo CD (GitOps), and Argo Rollouts canary releases with the golden-question and Prometheus SLO analyses and automatic rollback; HPA, metrics-server and the load generator.
- Observability: Prometheus and Grafana, ELK with Filebeat, and both dashboards generated as code.
- Infrastructure as code and security: the Ansible playbook (12 roles), Vault (Jenkins via AppRole, pods via the Agent Injector), the token-protected artifact server, and MLflow lineage for the trained adapters.
- The platform runbook, the project guide and this report.

## Shared

Both members chose the topic and architecture together, and each of us can explain the whole system end to end.

<div class="sign">
<div>Chandrahas<br>Signature: <br><br>Date:</div>
<div>Sunhith Reddy<br>Signature: <br><br>Date:</div>
</div>
