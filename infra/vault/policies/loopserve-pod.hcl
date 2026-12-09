# LoopServe pods (Kubernetes auth via the Agent Injector): the artifact server's access token. Read only.
path "secret/data/loopserve/artifacts" {
  capabilities = ["read"]
}
