#!/usr/bin/env bash
# The service over HTTP on this machine, for the tests of the app: tests/serve.sh [PORT, 8787]
#
# The real application in the service's own image, on a throwaway Postgres, with a fake Apple and the routes /test/... of
# tests/serve.py. When it is ready it prints one line of JSON: the address and the test user. Ctrl-C or SIGTERM removes all.
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${1:-8787}"
RUN="caloriest-serve-$$"
CLIENT=""
cleanup() {
  trap '' INT TERM
  docker rm -f "$RUN-api" "$RUN-db" >/dev/null 2>&1 || true
  docker network rm "$RUN" >/dev/null 2>&1 || true
  [ -z "$CLIENT" ] || wait "$CLIENT" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM

docker build -q --target test -t caloriest-api-test . >/dev/null
docker network create "$RUN" >/dev/null
docker run -d --name "$RUN-db" --network "$RUN" --memory 1g --memory-swap 1g --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_PASSWORD=test postgres:17-alpine -c wal_level=minimal -c max_wal_senders=0 -c max_wal_size=128MB -c min_wal_size=32MB >/dev/null
until docker exec "$RUN-db" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 0.2; done
docker create -i --name "$RUN-api" --network "$RUN" --memory 1g -p "127.0.0.1:$PORT:9999" -e PYTHONDONTWRITEBYTECODE=1 -e PORT="$PORT" \
  -e TEST_DATABASE_URL="postgresql://postgres:test@$RUN-db:5432/postgres" \
  caloriest-api-test sh -c 'tar -x && PYTHONPATH=/app:/app/tests exec python tests/serve.py' >/dev/null
# In the background and waited for, so that a signal reaches the cleanup at once.
tar -c --no-xattrs --exclude __pycache__ app migrations ops tests | docker start -ai "$RUN-api" &
CLIENT=$!
wait "$CLIENT"
