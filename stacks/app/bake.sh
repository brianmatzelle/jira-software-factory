#!/usr/bin/env bash
# Once, as root: where releases and the app's own data live. Python 3 and curl are in the base image; an app
# gets nothing else, and no network.
main() {
set -euo pipefail
install -d -o sosa -g sosa /srv/releases /srv/data
chmod +x /opt/sosa/stack/tools/*
echo "bake: app VM, $(python3 --version)"
}
main "$@"; exit $?
