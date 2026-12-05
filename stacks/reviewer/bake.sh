#!/usr/bin/env bash
# Once, as root, with the network open: what a programmer needs on any repository, and the unit that makes
# 127.0.0.1:3000 in the box the factory's git VM (tools/fwd).
main() {
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends git ca-certificates curl jq make ripgrep build-essential python3-venv python3-pytest
install -d -o sosa -g sosa /srv/work
install -d -m 0755 /srv/factory
cat > /etc/systemd/system/factory-fwd.service <<'UNIT'
[Unit]
Description=factory: 127.0.0.1:3000 in this box is the git VM, through the egress proxy (tools/fwd)
After=sosa-fwd.service

[Service]
EnvironmentFile=/etc/sosa/env
ExecStart=/usr/bin/python3 -I /opt/sosa/stack/tools/fwd
DynamicUser=yes
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT
systemctl enable factory-fwd.service
chmod +x /opt/sosa/stack/tools/*
echo "bake: $(git --version), $(python3 --version)"
}
main "$@"; exit $?
