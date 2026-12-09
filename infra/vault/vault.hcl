# Single-node Vault with file storage. TLS is off: the listener is reachable only on 127.0.0.1 and on
# the kind Docker network, and this is a laptop demo; a real deployment would terminate TLS here.
storage "file" {
  path = "/vault/file"
}

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true
}

api_addr      = "http://loopserve-vault:8200"
ui            = true
disable_mlock = true
