#!/usr/bin/env bash
# Runs the tests in the service's own image, with a throwaway Postgres. Arguments go to pytest.
set -euo pipefail
cd "$(dirname "$0")"

RUN="caloriest-test-$$"
docker build -q --target test -t caloriest-api-test . >/dev/null

cleanup() {
  docker rm -f "$RUN-db" >/dev/null 2>&1 || true
  docker network rm "$RUN" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network create "$RUN" >/dev/null
docker run -d --name "$RUN-db" --network "$RUN" --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_PASSWORD=test postgres:17-alpine >/dev/null
until docker exec "$RUN-db" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 0.2; done

tar -c --no-xattrs --exclude __pycache__ app tests pytest.ini | docker run --rm -i --network "$RUN" -e PYTHONDONTWRITEBYTECODE=1 \
  -e TEST_DATABASE_URL="postgresql://postgres:test@$RUN-db:5432/postgres" \
  caloriest-api-test sh -c 'tar -x && exec pytest -q -p no:cacheprovider "$@"' pytest "$@"
