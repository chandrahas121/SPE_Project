# Jenkins (AppRole): its JCasC secrets (Docker Hub, GitHub bot, webhook secret, admin password). Read only.
path "secret/data/loopserve/jenkins" {
  capabilities = ["read"]
}
