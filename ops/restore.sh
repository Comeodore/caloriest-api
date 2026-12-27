#!/usr/bin/env bash
# Restores a backup, whole or not at all:   ./restore.sh DUMP [more arguments for FINISH_RESTORE]
#
# After pg_restore alone the phones lose what they already sent, so this is the only way to restore. When a step fails, the
# service stays stopped: do not start it by hand, repair what failed and repeat the same command.
#
#   DATABASE         the name of the database, which exists: on a new server createdb first. The roles are made here without
#                    passwords: set them (\password) when a later step asks, and repeat
#   PG_CONTAINER     the container of Postgres
#   STOP_SERVICE, START_SERVICE    the commands
#   FINISH_RESTORE   `python finish_restore.py --photos FOLDER`, as caloriest_migrator
#   MIGRATE          optional: `python -m app.migrate up`, needed when START_SERVICE starts a newer image than the dump. An
#                    image that is more than one release older than the dump does not know its tables
set -euo pipefail
cd "$(dirname "$0")"
DUMP="${1:?the dump}"
shift
: "${DATABASE:?}" "${PG_CONTAINER:?}" "${STOP_SERVICE:?}" "${START_SERVICE:?}" "${FINISH_RESTORE:?}"
[ -s "$DUMP" ] || { echo "no such dump: $DUMP" >&2; exit 1; }

step="reading the dump"
stopped=""
trap '[ $? = 0 ] || echo "FAILED while $step.${stopped:+ The service is stopped.} Repair what is said above, then repeat this command." >&2' EXIT
inside() { docker exec -i "$PG_CONTAINER" sh -c "$1"; }
sql() { inside "exec psql -Xq -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d '$DATABASE'"; }

# To the end, so that a dump that is cut off is seen before anything is stopped.
inside 'exec pg_restore -f -' <"$DUMP" >/dev/null
# The image of a dump without the roles makes its tables itself, so its role must keep the rights to do so.
roles="$(inside 'exec pg_restore -s -f -' <"$DUMP" | grep -c 'OWNER TO caloriest_migrator' || true)"
step="stopping the service"
bash -c "$STOP_SERVICE"
stopped=yes
if [ "$roles" != 0 ]; then
  step="making the roles"
  sql <roles.sql >/dev/null
fi
step="restoring (nothing was changed)"
{
  # Not `pg_restore --clean`: it drops only what the dump knows, and stops at a newer table that refers to it.
  # The COMMIT comes only when the whole dump was read: without it psql ends the transaction with a rollback.
  echo "BEGIN; SET client_min_messages = warning; DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION pg_database_owner; GRANT USAGE ON SCHEMA public TO PUBLIC; COMMENT ON SCHEMA public IS 'standard public schema';"
  inside 'exec pg_restore -f -' <"$DUMP" && echo "COMMIT;"
} | sql >/dev/null
if [ "$roles" != 0 ]; then
  step="setting the rights"  # again: the dump brought its own rights and its own set_service_rights()
  sql <roles.sql >/dev/null
fi
if [ -n "${MIGRATE:-}" ]; then
  step="migrating"
  bash -c "$MIGRATE"
fi
step="finishing the restore"
bash -c "$FINISH_RESTORE \"\$@\"" finish "$@"
step="starting the service"
bash -c "$START_SERVICE"
echo "restored, and the service started"
