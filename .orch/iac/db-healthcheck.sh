# The healthcheck of skewer-db, and of the dev db in docker-compose.yaml. It also runs
# ALTER EXTENSION timescaledb UPDATE, which the image never does, once per container, in each
# database that has the extension. A failed update leaves the container unhealthy, which fails the
# deploy, while the server keeps running.

# TCP, because the temporary server that initialises an empty data folder listens on the socket only.
q() { psql -X -At -v ON_ERROR_STOP=1 -h 127.0.0.1 -U skewer "$@"; }
pg_isready -q -h 127.0.0.1 -U skewer -d skewer || exit 1
[ -e /tmp/timescaledb-updated ] && exit 0

# disable_load keeps these lookups from loading the installed version's library.
dbs=$(PGOPTIONS='-c timescaledb.disable_load=on' q -d skewer -c 'SELECT datname FROM pg_database WHERE datallowconn') || exit 1
for db in $dbs; do
  has=$(PGOPTIONS='-c timescaledb.disable_load=on' q -d "$db" -c "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'") || exit 1
  # TimescaleDB wants the update as the first command of its session.
  if [ -n "$has" ]; then q -d "$db" -c 'ALTER EXTENSION timescaledb UPDATE' || exit 1; fi
done
touch /tmp/timescaledb-updated
