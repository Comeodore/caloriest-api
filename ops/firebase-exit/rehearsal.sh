#!/usr/bin/env bash
# The whole move on this machine, before it is done on the server:   ./rehearsal.sh DUMP EXPORT
#
# DUMP is a pg_dump -Fc of production, EXPORT the folder that export.js wrote. rehearsal.py says what is real and what not.
# Everything it starts has a name of this run and is removed at the end. Needs docker, psql and python3. The folder of the
# export is only read, and nothing of the two people is printed.
set -euo pipefail
DUMP="$(cd "$(dirname "${1:?the dump}")" && pwd)/$(basename "$1")"
EXPORT="$(cd "${2:?the folder of the export}" && pwd)"
cd "$(dirname "$0")/../.."
PREVIOUS="${PREVIOUS:-2321110}" # the commit that runs in production
export RUN="caloriest-rehearsal-$$"
WORK="$(mktemp -d)"
touch "$WORK/.made-by-rehearsal"
cleanup() {
  trap '' INT TERM
  docker ps -aq --filter "name=^$RUN-" | xargs docker rm -f >/dev/null 2>&1 || true
  docker volume rm "$RUN-photos" >/dev/null 2>&1 || true
  docker network rm "$RUN" >/dev/null 2>&1 || true
  docker rmi -f "$RUN:service" "$RUN:ops" "$RUN:previous" >/dev/null 2>&1 || true
  [ -n "$WORK" ] && [ -f "$WORK/.made-by-rehearsal" ] && rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

docker build -q -t "$RUN:service" . >/dev/null
docker build -q --target ops -t "$RUN:ops" . >/dev/null
git archive "$PREVIOUS" | docker build -q -t "$RUN:previous" - >/dev/null
docker network create "$RUN" >/dev/null
docker volume create "$RUN-photos" >/dev/null
docker run -d --name "$RUN-db" --network "$RUN" --network-alias db --memory 1g --memory-swap 1g --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_PASSWORD=rehearsal -p 127.0.0.1::5432 postgres:17-alpine -c wal_level=minimal -c max_wal_senders=0 -c max_wal_size=128MB -c min_wal_size=32MB >/dev/null
until docker exec "$RUN-db" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 0.2; done
python3 -m venv "$WORK/venv"
"$WORK/venv/bin/pip" -q --disable-pip-version-check install asyncpg httpx "pyjwt[crypto]"
mkdir "$WORK/files"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD:$PWD/tests" "$WORK/venv/bin/python" ops/firebase-exit/rehearsal.py "$DUMP" "$EXPORT" "$WORK/files"
