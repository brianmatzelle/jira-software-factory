#!/usr/bin/env bash
# Once, as root, with the network open: git, and Forgejo's own binary at a pinned version, checked against the
# sha256 its release publishes. Its settings and secrets are made per box, at the first run (tools/run).
main() {
set -euo pipefail
set -a; . /etc/sosa/env; set +a
export DEBIAN_FRONTEND=noninteractive
V=@FORGEJO_VERSION@
case $(uname -m) in aarch64) A=arm64 ;; x86_64) A=amd64 ;; *) echo "no Forgejo binary for $(uname -m)" >&2; exit 1 ;; esac
apt-get update -q
apt-get install -y -q --no-install-recommends git ca-certificates curl
base=https://codeberg.org/forgejo/forgejo/releases/download/v$V
curl -fsSL --retry 3 -o /tmp/forgejo "$base/forgejo-$V-linux-$A"
curl -fsSL --retry 3 -o /tmp/forgejo.sha256 "$base/forgejo-$V-linux-$A.sha256"
echo "$(cut -d' ' -f1 /tmp/forgejo.sha256)  /tmp/forgejo" | sha256sum -c -
install -m 0755 /tmp/forgejo /usr/local/bin/forgejo && rm -f /tmp/forgejo /tmp/forgejo.sha256
install -d -o sosa -g sosa -m 0750 /srv/forge
rm -rf /srv/app && cp -a /opt/sosa/stack/seed /srv/app && chown -R sosa:sosa /srv/app
chmod +x /opt/sosa/stack/tools/*
echo "bake: $(forgejo --version)"
}
main "$@"; exit $?
