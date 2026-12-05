#!/usr/bin/env bash
main() {
set -euo pipefail
install -d -o sosa -g sosa /srv/factory
chmod +x /opt/sosa/stack/tools/*
echo "bake: orchestrator"
}
main "$@"; exit $?
