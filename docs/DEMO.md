# LoopServe demo runbook

Step by step for the live demo and viva (about 15 minutes), and for recording the backup video.
The brief says the pipeline **must genuinely run during the viva**; recordings alone don't earn the
deployment and observability marks. URLs and logins: [infra/README.md](../infra/README.md#urls-and-logins).

## 1. Before the demo (start 30 minutes early)

1. **Free memory.** Close ChatGPT, extra Chrome windows and other IDEs. The platform needs about 7 GB
   free (`free -h`, "available" column).
2. **Start everything.** After a reboot or stop, Vault comes back sealed and Jenkins can't start until it's
   unsealed. One command handles the order:

   ```bash
   cd ansible && ansible-playbook site.yml        # 5–10 min; ends with failed=0
   ```

3. **Check it's healthy.** Point kubectl at the kind cluster first; another project on this laptop
   (minikube) may have switched the current context:

   ```bash
   kubectl config use-context kind-loopserve
   kubectl -n argocd get application loopserve                 # Synced  Healthy
   kubectl argo rollouts get rollout loopserve -n loopserve    # Status: ✔ Healthy
   curl -s -H 'Host: loopserve.localhost' http://127.0.0.1:8088/api/version
   docker ps --format '{{.Names}}' | grep loopserve            # jenkins, vault, ngrok, es, kibana, mlflow, artifacts, control-plane
   ```

   On GitHub, open **Settings → Webhooks → Recent deliveries** (the repo owner's view). A
   redelivered ping should return 200. If it doesn't, ngrok isn't up: `--tags jenkins` restarts it.
4. **Open the tabs** in this order:

   | Tab | URL |
   |---|---|
   | App | http://loopserve.localhost:8088 |
   | Jenkins | http://localhost:8085 → `loopserve` job |
   | Argo CD | http://argocd.localhost:8088 → `loopserve` app |
   | Argo Rollouts | http://rollouts.localhost:8088 |
   | Grafana | http://grafana.localhost:8088 → "LoopServe" dashboard |
   | Kibana | http://localhost:5601 → "LoopServe requests" dashboard |
   | Vault | http://127.0.0.1:8200/ui |
   | MLflow | http://localhost:5000 |

5. Ask the app two questions so the dashboards aren't empty, for example "How many students are
   there?" and "Delete all students" (shows `unsafe_sql`).

## 2. The demo

| # | Show | Do | What should happen | Time |
|---|---|---|---|---|
| 1 | **Architecture** | Report §2 diagram | One-minute walk: push → Jenkins → Docker Hub → GitOps → Argo canary → users; metrics and logs | 1 min |
| 2 | **Push a change** | Edit the release note in `loopserve/static/index.html`, commit, `git push` | Jenkins build starts from the webhook within seconds. Guard → Test (455 tests) → Build → Trivy → Push → Deploy (bot commit) → Verify | ~1.5 min to Docker Hub |
| 3 | **GitOps + canary** | Argo CD tab, then Rollouts tab | Argo syncs the bot commit (≤ 60 s). Canary 20% → golden-question Job → 50% → pause → SLO check → 100%. Point out stable vs canary at `stable.` / `canary.loopserve.localhost:8088` | 4.5–5 min |
| 4 | **Change is live** | Refresh the app | New release note; the version panel at the top and `/api/version` show the new version and revision. Jenkins goes green only now | — |
| 5 | **Observability** | Grafana, then Kibana | Grafana: request rate, p95 by revision, model-error ratio vs SLO. Kibana: filter by the new `revision`; open one `request_id`; show an `unsafe_sql` attempt | 2 min |
| 6 | **Automatic rollback** | Add `faultErrorRate: "0.5"` under `app:` in `deploy/env/local/values.yaml`; commit `demo: inject a bad release`; push | Jenkins skips it (deploy-only). Argo syncs; the golden Job fails (~0.3 accuracy); the rollout **aborts in under a minute**; users stay on stable | ~2 min |
| 7 | **Undo** | `git revert HEAD && git push` | Argo syncs back; the rollout returns to Healthy on the stable version | ~1 min |
| 8 | **Scaling** | Set `loadgen.enabled: true` in the values file, push (or show the earlier run in Grafana) | HPA scales 1 → 3 pods in Grafana within a few minutes. Turn it off afterwards | optional |
| 9 | **Secrets** | Vault UI; then `docker exec loopserve-jenkins env \| grep -i -E 'token\|pass'` | Two secret paths with one policy each; Jenkins' environment holds only the AppRole IDs | 1 min |
| 10 | **IaC** | `cd ansible && ansible-playbook site.yml --tags elk` | Rebuilds one layer; a full run reports `changed=0` | 1 min |
| 11 | **MLOps** | MLflow: compare the good and degraded runs | Params, accuracy vs champion, gate result, source commit, files | 1 min |

The bad-model demo is a variant of step 6. Set `adapter.version: a20261128-2051-degraded` and
`adapter.sha256: 9f6628b24a46663dc24b1fea317c01270ec4cdcfe6ad72e02fb2b081053dca06`. The golden Job
scores it 0.533 < 0.6 and the rollout aborts. Revert the same way.

## 3. If something goes wrong

| Problem | Fix |
|---|---|
| The push doesn't start a build | Jenkins → `loopserve` → **Build with Parameters**. Then check the webhook deliveries and the ngrok container |
| The laptop slows down (load climbs, pods restart) | `docker compose -f infra/elk/docker-compose.yml stop` frees ~2 GB. Show Kibana first, or show it from the recording |
| Pods crash-loop with `Unauthorized` after a reboot (CoreDNS not ready) | The clock jumped at boot and the pods' tokens went stale. Rerun `ansible-playbook site.yml`: it detects this and recreates the pods |
| Jenkins won't start | Vault is sealed: `cd ansible && ansible-playbook site.yml --tags vault,jenkins,artifacts` |
| The rollout is stuck `Degraded` after the rollback demo | Expected until the revert lands. Push the revert; `kubectl argo rollouts retry rollout loopserve -n loopserve` if needed |
| A canary takes longer than usual | New pods warm both model slots before they're ready (10–12 s each); the SLO step needs 2 minutes of traffic |

## 4. Recording the backup video

The brief asks for a short screen recording of a full pipeline run, in case the live demo fails.
1. Close notifications. Use GNOME's recorder (**Ctrl + Shift + Alt + R**; press again to stop), or OBS.
2. Record demo steps 2–5 in one take: the push, the Jenkins stages, Argo CD, the canary in Rollouts, the
   app refresh, then Grafana and Kibana. That's about 8–10 minutes. Record the rollback (step 6) as a
   second clip.
3. Keep the video outside the repo (GitHub rejects large files). Upload it wherever the course asks.

## 5. After the demo

- Revert any demo commits still in `deploy/` (`faultErrorRate`, `loadgen`, the degraded adapter).
- To free the laptop, stop the stacks. State is kept:

  ```bash
  docker stop loopserve-jenkins loopserve-artifacts loopserve-ngrok loopserve-kibana loopserve-es \
    loopserve-mlflow loopserve-vault loopserve-control-plane
  ```

## 6. Viva preparation

Each member is examined on their own understanding of the whole system. Read
[PROJECT_GUIDE.md](PROJECT_GUIDE.md) (plain-language walk-through, folder by folder) and the report.
Questions worth rehearsing:
- What happens, stage by stage, between `git push` and the change appearing in the browser? Which
  commit doesn't trigger a build, and why?
- Why a canary, and what exactly makes it abort? Why did the golden Job grade the wrong pods at first?
- How do Jenkins and the pods get their secrets? What can each one *not* read?
- What does Argo CD watch, and why only `deploy/`? What would happen if someone `kubectl edit`ed the Rollout?
- How does the HPA decide to scale? Where do the Grafana numbers come from?
- What does the SQL guard allow, and why is a regex not enough?
- How was the adapter trained, and why is a synthetic test set a weak claim of accuracy?
