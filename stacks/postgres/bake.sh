#!/usr/bin/env bash
# Once, as root, with the network open: PostgreSQL 16 from Ubuntu's archive, and an empty cluster owned by the
# agent's user, who is the one the keeper runs it as. The role and database the hub uses are made per box, by
# `factory up`, so no password is in the image.
main() {
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends postgresql-16 postgresql-client-16
# the package makes a cluster of its own on 5432, which is the keeper's stable port: it goes
pg_dropcluster --stop 16 main 2>/dev/null || true
systemctl disable postgresql.service 2>/dev/null || true
install -d -o sosa -g sosa -m 0700 /srv/pgdata
install -d -o sosa -g sosa -m 0755 /srv/pgrun
rm -rf /srv/app && cp -a /opt/sosa/stack/seed /srv/app && chown -R sosa:sosa /srv/app
sudo -u sosa /usr/lib/postgresql/16/bin/initdb -D /srv/pgdata -U postgres --auth-local=trust --auth-host=scram-sha-256 -E UTF8 >/dev/null
cat >> /srv/pgdata/postgresql.conf <<'CONF'
listen_addresses = '127.0.0.1'
unix_socket_directories = '/srv/pgrun'
password_encryption = 'scram-sha-256'
max_connections = 100
shared_buffers = '256MB'
synchronous_commit = on
CONF
chmod +x /opt/sosa/stack/tools/*
echo "bake: $(/usr/lib/postgresql/16/bin/postgres --version)"
}
main "$@"; exit $?
