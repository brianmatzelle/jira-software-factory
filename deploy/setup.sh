#!/usr/bin/env bash
# setup.sh: one-time host setup, on the machine that runs the factory. Safe to run again.
#   1. ~/.sosa-factory: a sosa home of the factory's own (the hypervisor and the base image, taken from a sosa
#      home already on this host when there is one, else sosa's install.sh fetches them)
#   2. ~/.factory/venv: the hub's Python (psycopg, PyYAML)
#   3. the user units: sosad-factory, factory-hub, cloudflared-factory (the daemon is started; the others are not)
set -euo pipefail
REPO=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
SOSA=${SOSA_REPO:-$HOME/projects/active/sosa}
H=$HOME/.sosa-factory
[ -f "$SOSA/sosa/daemon.py" ] || { echo "no sosa checkout at $SOSA (SOSA_REPO=...)" >&2; exit 1; }
mkdir -p "$H"/{bin,images,stacks,boxes,dl}; chmod 700 "$H"
FROM=${SOSA_FROM:-$HOME/.sosa-cade}
ARCH=$(uname -m | sed 's/aarch64/arm64/; s/x86_64/amd64/')
if [ ! -x "$H/bin/cloud-hypervisor" ] || [ ! -s "$H/images/noble-$ARCH.raw" ]; then
  if [ -x "$FROM/bin/cloud-hypervisor" ] && [ -s "$FROM/images/noble-$ARCH.raw" ]; then
    echo "== the hypervisor and the base image, from $FROM"
    cp -a "$FROM"/bin/. "$H/bin/"
    cp --sparse=always "$FROM/images/noble-$ARCH.raw" "$H/images/noble-$ARCH.raw"
  else
    echo "== the hypervisor and the base image, from sosa's install.sh"
    SOSA_HOME=$H "$SOSA/install.sh"
  fi
fi
echo "== the hub's Python"
mkdir -p "$HOME/.factory"; chmod 700 "$HOME/.factory"
[ -x "$HOME/.factory/venv/bin/python" ] || /usr/bin/python3 -m venv "$HOME/.factory/venv"
"$HOME/.factory/venv/bin/pip" install -q 'psycopg[binary]>=3.2,<4' 'PyYAML>=6,<7'
echo "== user units"
mkdir -p "$HOME/.config/systemd/user"
for u in "$REPO"/units/*.service; do
  sed -e "s|@REPO@|$REPO|g" -e "s|@SOSA@|$SOSA|g" "$u" > "$HOME/.config/systemd/user/$(basename "$u")"
done
systemctl --user daemon-reload
systemctl --user enable --now sosad-factory.service
echo "next: $REPO/bin/factory up     (then: systemctl --user enable --now factory-hub)"
[ -s "$H/anthropic-key" ] || echo "NOTE: no Claude key at $H/anthropic-key yet. Put one there (mode 600) and restart sosad-factory; until then agents can't think."
