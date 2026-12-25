#!/usr/bin/env bash
# Deploys the committed HEAD, and can start an earlier image again.
#
#   ./deploy.sh                  build HEAD on the server and swap it in
#   ./deploy.sh rollback [tag]   swap in the previous image, or the named one
#   ./deploy.sh images           list the images that can be started again
#
# A new container first has to answer /healthz beside the running one. If it does not, or if it
# fails after the swap, the old container keeps (or gets back) its place.
# `:latest` is the image that runs, `:previous` the one that ran before it.
#
# A deploy applies the pending files of migrations/ first, after a dump of the database, while the old container
# still runs: every migration works with the image before it. A rollback changes no schema.
#
# HOST=user@your-server is required, and DB_CONTAINER, the container of Postgres, when there is something to migrate.
# The server needs bash, docker and curl, and in REMOTE_DIR the files .env and firebase-adc.json. This script never
# copies or replaces them, nor images/. apple-key.p8 there is the key of Sign in with Apple; without it nobody signs in with
# Apple, and everything else works. .env.migrate there holds MIGRATION_DATABASE_URL, the role that may change the
# schema; without that file the migrations run as the role of the service.
set -euo pipefail

SSH_PORT="${SSH_PORT:-22}"
REMOTE_DIR="${REMOTE_DIR:-/root/caloriest-api}"
IMAGE="${IMAGE:-caloriest-api}"
CONTAINER="${CONTAINER:-caloriest-api}"
HOST_PORT="${HOST_PORT:-9995}" # only when there is no container yet to take the port from
HEALTH_SECONDS="${HEALTH_SECONDS:-30}"
DB_CONTAINER="${DB_CONTAINER:-}"
BACKUP_DIR="${BACKUP_DIR:-$REMOTE_DIR-backups}" # not inside REMOTE_DIR: the copy of the code deletes what it does not know
KEEP=5

REVISION=org.opencontainers.image.revision

say() { echo "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

# ---- On the server. This file is piped to its bash, which then runs on_server_main. ----

exists() { docker container inspect "$1" >/dev/null 2>&1; }
container_image() { docker container inspect -f '{{.Image}}' "$1" 2>/dev/null; }
image_id() { docker image inspect -f '{{.Id}}' "$1" 2>/dev/null; }
image_commit() { docker image inspect -f "{{index .Config.Labels \"$REVISION\"}}" "$1"; }

# "<tag> <image id>" of every dated image of this service, newest first
dated_images() {
  docker images --no-trunc --format '{{.Tag}} {{.ID}}' "$IMAGE" | { grep -E '^[0-9]{8}-[0-9]{6}-' || true; } | sort -r
}

dated_tag() { dated_images | awk -v id="$1" '$2 == id && !found { print $1; found = 1 }'; }

# For an image that an older version of this script started: the date is when that happened.
give_running_image_a_dated_tag() {
  local started commit
  [ -z "$(dated_tag "$OLD_IMAGE")" ] || return 0
  # The creation time of a container is always UTC; the one of an image can be in the zone of the server.
  started="$(docker container inspect -f '{{.Created}}' "$CONTAINER" |
    sed -E 's/^(.{4})-(..)-(..)T(..):(..):(..).*/\1\2\3-\4\5\6/')"
  commit="$(image_commit "$OLD_IMAGE")"
  commit="${commit:-unknown}"
  docker tag "$OLD_IMAGE" "$IMAGE:$started-${commit:0:7}"
}

check_secrets() {
  local file
  mkdir -p "$REMOTE_DIR"
  for file in .env firebase-adc.json; do
    [ -s "$REMOTE_DIR/$file" ] || die "$REMOTE_DIR/$file is missing on the server"
  done
}

run_container() { # name, image, more options of docker run
  local name="$1" image="$2"
  shift 2
  [ ! -s "$REMOTE_DIR/apple-key.p8" ] || set -- -v "$REMOTE_DIR/apple-key.p8:/app/apple-key.p8:ro" "$@"
  docker run -d --name "$name" \
    --env-file "$REMOTE_DIR/.env" \
    -v "$REMOTE_DIR/firebase-adc.json:/app/firebase-adc.json:ro" \
    -v "$REMOTE_DIR/images:/data/images" \
    "$@" "$image" >/dev/null
}

migrate() { # image, command
  local env_file="$REMOTE_DIR/.env"
  [ ! -s "$REMOTE_DIR/.env.migrate" ] || env_file="$REMOTE_DIR/.env.migrate"
  docker run --rm --env-file "$env_file" "$1" python -m app.migrate "$2" 2>&1
}

dump_database() { # name of the file
  local database file="$BACKUP_DIR/$1.dump"
  [ -n "$DB_CONTAINER" ] || die "set DB_CONTAINER, the container of Postgres on the server, for the dump before a migration"
  database="$(sed -nE 's#^DATABASE_URL=[^?]*/([A-Za-z0-9_-]+)(\?.*)?$#\1#p' "$REMOTE_DIR/.env")"
  [ -n "$database" ] || die "DATABASE_URL in .env does not end with the name of a database"
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  (umask 077 && docker exec "$DB_CONTAINER" sh -c 'exec pg_dump -Fc -U "$POSTGRES_USER" "$1"' sh "$database" >"$file.part") &&
    docker exec -i "$DB_CONTAINER" pg_restore -l <"$file.part" >/dev/null ||
    { rm -f "$file.part"; die "the dump before the migration failed, nothing was changed"; }
  mv "$file.part" "$file"
  say "    dump: $file"
  find "$BACKUP_DIR" -name '*.dump' | sort -r | tail -n +$((KEEP + 1)) | while read -r file; do rm -f "$file"; done
}

update_schema() { # image, tag
  local pending
  pending="$(migrate "$1" pending)" || { say "$pending"; die "the state of the schema is unclear, nothing was changed"; }
  [ -n "$pending" ] || return 0
  say "==> migrate the database:" $pending
  dump_database "$2"
  migrate "$1" up || die "the migration failed and was undone, the old container still runs"
}

published_port() {
  docker container inspect -f '{{range .HostConfig.PortBindings}}{{range .}}{{println .HostPort}}{{end}}{{end}}' "$1" | head -1
}

healthy() { # container, port
  local end=$((SECONDS + HEALTH_SECONDS))
  while [ "$SECONDS" -lt "$end" ]; do
    [ "$(curl -s -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:$2/healthz")" != 200 ] || return 0
    [ "$(docker container inspect -f '{{.State.Running}}' "$1")" = true ] || return 1
    sleep 1
  done
  return 1
}

# The output leaves the server, so the values of .env are blanked wherever a log line repeats them.
show_log() {
  say "    last log lines of $1:"
  docker logs --tail 40 "$1" 2>&1 | awk '
    NR == FNR { at = index($0, "="); value = substr($0, at + 1); if (at && length(value) >= 8) secret[value]; next }
    {
      for (value in secret)
        while (at = index($0, value)) $0 = substr($0, 1, at - 1) "***" substr($0, at + length(value))
      print "    | " $0
    }' "$REMOTE_DIR/.env" -
}

put_old_back() {
  if exists "$CONTAINER-old"; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
    docker rename "$CONTAINER-old" "$CONTAINER"
  fi
  docker start "$CONTAINER" >/dev/null
}

BUILT=""
SWAPPING=""
OLD_IMAGE=""

# Every way out of a release passes here, a lost connection included: a failure only has to say what went wrong.
finish_release() {
  local status=$?
  set +e
  trap '' HUP INT TERM PIPE
  docker rm -f "$CONTAINER-next" >/dev/null 2>&1
  if [ -n "$SWAPPING" ] && [ -n "$OLD_IMAGE" ]; then
    say "==> put the old container back"
    if put_old_back && healthy "$CONTAINER" "$(published_port "$CONTAINER")"; then
      say "    it answers again"
    else
      say "    WARNING: it does not answer /healthz"
    fi
  elif [ -n "$SWAPPING" ]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1
  fi
  if [ "$status" -ne 0 ] && [ -n "$BUILT" ]; then
    docker rmi "$BUILT" >/dev/null 2>&1
  fi
  exit "$status"
}

release() { # tag, "built" when the image is new
  local tag="$1" image new port host_port
  check_secrets
  new="$(image_id "$IMAGE:$tag")" || die "there is no image $IMAGE:$tag, see ./deploy.sh images"
  [ "$tag" != previous ] || tag="$(dated_tag "$new")"
  image="$IMAGE:$tag"
  [ -z "$2" ] || BUILT="$image"
  trap finish_release EXIT
  trap 'exit 1' HUP INT TERM PIPE

  # Left by a release that was cut off, for example by a reboot.
  docker rm -f "$CONTAINER-next" >/dev/null 2>&1 || true
  if exists "$CONTAINER-old"; then
    if exists "$CONTAINER" && healthy "$CONTAINER" "$(published_port "$CONTAINER")"; then
      docker rm "$CONTAINER-old" >/dev/null
    else
      put_old_back
    fi
  fi

  if exists "$CONTAINER"; then
    OLD_IMAGE="$(container_image "$CONTAINER")"
    host_port="$(published_port "$CONTAINER")"
    give_running_image_a_dated_tag
  fi
  host_port="${host_port:-$HOST_PORT}"

  [ -z "$2" ] || update_schema "$image" "$tag"

  say "==> try $tag beside the running container"
  # No emoji job, by night or after a change, in a container that is only tried. BACKFILL_COLLECTIONS is what the release before this switch reads,
  # and a rollback tries that one here too.
  run_container "$CONTAINER-next" "$image" -e BACKFILL_ENABLED=false -e BACKFILL_COLLECTIONS= -p 127.0.0.1::9999
  port="$(docker port "$CONTAINER-next" 9999/tcp | head -1 | sed 's/.*://')"
  if ! healthy "$CONTAINER-next" "$port"; then
    show_log "$CONTAINER-next"
    die "$tag does not answer /healthz, nothing was changed"
  fi
  docker rm -f "$CONTAINER-next" >/dev/null

  say "==> swap, port $host_port"
  SWAPPING=1
  if [ -n "$OLD_IMAGE" ]; then
    docker stop "$CONTAINER" >/dev/null
    docker rename "$CONTAINER" "$CONTAINER-old"
  fi
  run_container "$CONTAINER" "$image" --restart unless-stopped -p "$host_port:9999"
  if ! healthy "$CONTAINER" "$host_port"; then
    show_log "$CONTAINER"
    die "$tag does not answer /healthz on port $host_port"
  fi
  SWAPPING=""
  BUILT=""

  docker tag "$image" "$IMAGE:latest"
  if [ -n "$OLD_IMAGE" ]; then
    [ "$OLD_IMAGE" = "$new" ] || docker tag "$OLD_IMAGE" "$IMAGE:previous"
    docker rm "$CONTAINER-old" >/dev/null
  fi
  remove_old_images
  docker ps --filter "name=^$CONTAINER\$" --format '    {{.Names}}  {{.Status}}  {{.Ports}}'
  say "==> $tag is running"
}

remove_old_images() {
  local tag
  dated_images | awk -v keep="$KEEP" -v running="$(image_id "$IMAGE:latest")" \
    -v previous="$(image_id "$IMAGE:previous")" '
    !($2 in rank) { rank[$2] = ++count }
    rank[$2] > keep && $2 != running && $2 != previous { print $1 }' |
    while read -r tag; do
      say "    remove old image $tag"
      docker rmi "$IMAGE:$tag" >/dev/null || true
    done
}

list_images() {
  local running previous tag id note
  running="$(container_image "$CONTAINER" || true)"
  previous="$(image_id "$IMAGE:previous" || true)"
  dated_images | while read -r tag id; do
    note=""
    [ "$id" != "$running" ] || note="  running"
    [ "$id" != "$previous" ] || note="  previous"
    printf '%s  %s%s\n' "$tag" "$(image_commit "$id")" "$note"
  done
}

on_server_main() {
  case "$1" in
    check) check_secrets ;;
    release) release "$2" "${3:-}" ;;
    images) list_images ;;
  esac
}

# ---- On this machine. ----

on_server() {
  ssh -p "$SSH_PORT" "$HOST" "$(printf '%q ' env "REMOTE_DIR=$REMOTE_DIR" "IMAGE=$IMAGE" "CONTAINER=$CONTAINER" \
    "HOST_PORT=$HOST_PORT" "HEALTH_SECONDS=$HEALTH_SECONDS" "DB_CONTAINER=$DB_CONTAINER" "BACKUP_DIR=$BACKUP_DIR" bash -s -- --on-server "$@")" <deploy.sh
}

deploy() {
  local commit tag
  [ -z "$(git status --porcelain --untracked-files=no)" ] || die "there are uncommitted changes, commit or stash them first"
  commit="$(git rev-parse HEAD)"
  tag="$(date -u +%Y%m%d-%H%M%S)-$(git rev-parse --short=7 "$commit")"
  on_server check

  say "==> build $IMAGE:$tag"
  git archive "$commit" |
    ssh -p "$SSH_PORT" "$HOST" "$(printf '%q ' docker build -t "$IMAGE:$tag" --label "$REVISION=$commit" -)"

  on_server release "$tag" built

  say "==> copy the code to $REMOTE_DIR"
  CODE="$(mktemp -d)"
  trap 'rm -rf "$CODE"' EXIT
  mkdir "$CODE/code" # rsync gives the remote folder the mode of this one, and mktemp makes a private one
  git archive "$commit" | tar -x -C "$CODE/code"
  rsync -az --delete -e "ssh -p $SSH_PORT" \
    --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
    --exclude '/.env*' --exclude '/firebase-adc.json' --exclude '*.pem' --exclude '*.p8' --exclude '/images' \
    "$CODE/code/" "$HOST:$REMOTE_DIR/" || die "the service is deployed, but the copy of its code is not up to date"
}

main() {
  if [ "${1:-}" = --on-server ]; then
    shift
    on_server_main "$@"
    return
  fi
  : "${HOST:?set HOST, e.g. user@your-server}"
  cd "$(dirname "$0")"
  case "${1:-deploy}" in
    deploy) deploy ;;
    rollback) on_server release "${2:-previous}" ;;
    images) on_server images ;;
    *) die "usage: ./deploy.sh [rollback [tag] | images]" ;;
  esac
}

# The server reads this file from its standard input: take that away from the commands, and stop reading here.
main "$@" </dev/null
exit
