#!/usr/bin/env bash
# Restores a backup, whole or not at all:   ./restore.sh DUMP [more arguments for FINISH_RESTORE]
#
# stop the service -> the roles, when the dump has them -> everything in `public` is replaced by the dump, in one
# transaction -> MIGRATE -> IMPORT -> finish_restore.py -> start the service. There is no other way to restore: after
# pg_restore alone the phones lose what they already sent. When a step fails, the service stays stopped, and nobody starts it
# by hand: what failed is above the last line, and after that is repaired the same command is repeated.
#
# The dump may be older than the last migrations: nothing of the newer tables is left, so an image of that time fits it.
#   DATABASE                 the name of the database, which exists. On a new server: createdb first; the roles are
#                            made here without passwords, so set them (\password) when a later step asks, and repeat
#   PG_CONTAINER             the container of Postgres; its superuser restores
#   STOP_SERVICE, START_SERVICE, FINISH_RESTORE    the commands; the last one, `python finish_restore.py --photos FOLDER`, runs
#                            as caloriest_migrator
#   MIGRATE                  optional: `python -m app.migrate up`, when START_SERVICE starts a newer image than the dump. The
#                            other way round nothing helps: an image that is older than the dump by more than one release
#                            does not know its tables. Start the image of that time, or a newer one
#   IMPORT                   optional: `python3 -I import.py EXPORT --account ...` as at the switch, when the dump is from
#                            before the import. It has to run here, before the new epoch: then the phones that worked
#                            since are ahead of the import and give their copies back.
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

# To the end, also as text: a dump that is cut off is seen before anything is stopped.
inside 'exec pg_restore -f -' <"$DUMP" >/dev/null
# The roles are of the server and not of the dump. A dump from before roles.sql has none, and the image of that time makes
# its tables itself: it must keep the rights to do so.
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
  # `pg_restore --clean` drops only what the dump knows, and stops at a newer table that refers to it.
  # The COMMIT comes only when the whole dump was read: without it psql ends the transaction with a rollback.
  echo "BEGIN; SET client_min_messages = warning; DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION pg_database_owner; GRANT USAGE ON SCHEMA public TO PUBLIC; COMMENT ON SCHEMA public IS 'standard public schema';"
  inside 'exec pg_restore -f -' <"$DUMP" && echo "COMMIT;"
} | sql >/dev/null
if [ "$roles" != 0 ]; then
  step="setting the rights"  # again: the dump brought those of its day, and an older set_service_rights()
  sql <roles.sql >/dev/null
fi
if [ -n "${MIGRATE:-}" ]; then
  step="migrating"
  bash -c "$MIGRATE"
fi
if [ -n "${IMPORT:-}" ]; then
  step="importing"
  bash -c "$IMPORT"
fi
step="finishing the restore"
bash -c "$FINISH_RESTORE \"\$@\"" finish "$@"
step="starting the service"
bash -c "$START_SERVICE"
echo "restored, and the service started"
