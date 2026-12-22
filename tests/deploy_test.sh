#!/usr/bin/env bash
# Runs deploy.sh against the local Docker, with stand-ins for ssh and rsync and a tiny image that
# answers /healthz. Touches no server and nothing that it did not create.
set -euo pipefail
cd "$(dirname "$0")/.."

NAME="caloriest-deploytest-$$"
WORK="$(mktemp -d "$HOME/.$NAME-XXXXXX")" # not $TMPDIR: a Docker VM on macOS sees only the home folder
SERVER="$WORK/server/caloriest"
REPO="$WORK/repo"
OUT="$WORK/out"
SECRET="deploytest-secret-value"

cleanup() {
  local status=$?
  set +e
  [ "$status" -eq 0 ] || { echo "--- the last output of deploy.sh"; cat "$OUT"; }
  docker ps -aq --filter "label=$NAME" | xargs docker rm -f >/dev/null 2>&1
  docker images -q --filter "label=$NAME" | sort -u | xargs docker rmi -f >/dev/null 2>&1
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

# ---- the stand-ins

export HOST="deploy-test.invalid" REMOTE_DIR="$SERVER" IMAGE="$NAME" CONTAINER="$NAME" HEALTH_SECONDS=10
PORT=""
until [ -n "$PORT" ] && ! nc -z 127.0.0.1 "$PORT" 2>/dev/null; do PORT=$((20000 + RANDOM % 10000)); done
export HOST_PORT="$PORT"

mkdir -p "$WORK/bin" "$SERVER/images" "$REPO/app"
cat >"$WORK/bin/ssh" <<'STUB'
#!/bin/bash
# Like the real one: a clean environment, another folder, and the arguments joined into one command.
[ "$1 $3" = "-p $HOST" ] || { echo "unexpected ssh $*" >&2; exit 99; }
shift 3
cd /
exec env -i PATH="$PATH" HOME="$HOME" ${DOCKER_HOST:+DOCKER_HOST="$DOCKER_HOST"} /bin/bash -c "$*"
STUB
cat >"$WORK/bin/rsync" <<STUB
#!/bin/bash
args=()
while [ \$# -gt 0 ]; do
  case "\$1" in
    -e) shift ;;
    "\$HOST":*) args+=("\${1#*:}") ;;
    *) args+=("\$1") ;;
  esac
  shift
done
exec "$(command -v rsync)" "\${args[@]}"
STUB
chmod +x "$WORK/bin/ssh" "$WORK/bin/rsync"
export PATH="$WORK/bin:$PATH"

printf 'ADMIN_TOKEN=%s\nBACKFILL_COLLECTIONS=foods\n' "$SECRET" >"$SERVER/.env"
echo '{"key": "adc"}' >"$SERVER/firebase-adc.json"
echo photo >"$SERVER/images/photo.jpg"
secrets() { (cd "$SERVER" && ls -li .env firebase-adc.json images/photo.jpg && cksum .env firebase-adc.json images/photo.jpg); }
SECRETS_BEFORE="$(secrets)"

printf 'FROM busybox:1.37\nLABEL %s=1\nSTOPSIGNAL SIGKILL\nWORKDIR /app\n' "$NAME" | docker build -q -t "$NAME-base" - >/dev/null

cp deploy.sh "$REPO/"
printf 'FROM %s\nCOPY app/ ./\nCMD ["sh", "start.sh"]\n' "$NAME-base" >"$REPO/Dockerfile"
cat >"$REPO/app/start.sh" <<'STUB'
echo "stub $(cat version) starts with token $ADMIN_TOKEN"
[ "$(cat mode)" != crash ] || exit 1
mkdir -p /www
case "$(cat mode)" in
  good) [ ! -s /app/firebase-adc.json ] || [ ! -s /data/images/photo.jpg ] || cp version /www/healthz ;;
  good-beside) [ "${BACKFILL_COLLECTIONS-unset}" != "" ] || cp version /www/healthz ;;
esac
exec httpd -f -p 9999 -h /www
STUB
echo "not committed" >"$REPO/notes.txt"

commit() { # version, mode
  echo "$1" >"$REPO/app/version"
  echo "$2" >"$REPO/app/mode"
  git -C "$REPO" add app Dockerfile deploy.sh
  git -C "$REPO" -c user.name=test -c user.email=test@test.invalid -c commit.gpgsign=false -c core.hooksPath=/dev/null \
    commit -qm "$1"
}
git init -q "$REPO"

# ---- the checks

scenario() { echo "- $* [${SECONDS}s]"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
succeeds() { "$REPO/deploy.sh" "$@" >"$OUT" 2>&1 || fail "deploy.sh $* did not succeed"; }
fails() { ! "$REPO/deploy.sh" "$@" >"$OUT" 2>&1 || fail "deploy.sh $* did not fail"; }
same() { [ "$2" = "$3" ] || fail "$1: expected '$2', got '$3'"; }
said() { grep -qF -- "$1" "$OUT" || fail "the output does not say '$1'"; }

id_of() { docker image inspect -f '{{.Id}}' "$1"; }
dated() { docker images --format '{{.Tag}}' "$NAME" | grep -E '^[0-9]{8}-[0-9]{6}-' | sort; }
dated_are() { same "dated images" "$(printf '%s\n' "$@" | sort)" "$(dated)"; }
tag_of() { dated | grep -- "-$(git -C "$REPO" rev-parse --short=7 "$1")\$"; }
container() { docker container inspect -f '{{.Id}} {{.Config.Image}} {{.HostConfig.RestartPolicy.Name}}' "$NAME"; }

serves() { # version
  same "version on port $PORT" "$1" "$(curl -s -m 3 "http://127.0.0.1:$PORT/healthz")"
  same "containers" "$NAME" "$(docker ps -a --filter "label=$NAME" --format '{{.Names}}')"
  same "restart policy" unless-stopped "$(docker container inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$NAME")"
  same "secrets and photos" "$SECRETS_BEFORE" "$(secrets)"
  ! grep -qF "$SECRET" "$OUT" || fail "the output shows a value of .env"
}

scenario "uncommitted changes are refused"
commit v1 good
echo changed >>"$REPO/app/version"
fails
said "uncommitted changes"
same "images" "" "$(docker images -q "$NAME")"
git -C "$REPO" checkout -q app/version

scenario "a server without the secrets is refused"
mv "$SERVER/.env" "$WORK/env"
fails
said ".env is missing"
mv "$WORK/env" "$SERVER/.env"

scenario "first deploy"
succeeds
serves v1
v1="$(tag_of HEAD)"
same "latest" "$(id_of "$NAME:$v1")" "$(id_of "$NAME:latest")"
same "commit of the image" "$(git -C "$REPO" rev-parse HEAD)" \
  "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$NAME:$v1")"
same "code on the server" "$(git -C "$REPO" ls-files)" "$(cd "$SERVER" && find . -type f ! -name .env ! -name '*.json' ! -name '*.jpg' | sed 's|^\./||' | sort)"
fails rollback
said "no image $NAME:previous"

scenario "second deploy, from an image without a date, on the same port"
docker rmi "$NAME:$v1" >/dev/null
echo old >"$SERVER/app/removed-since.py"
commit v2 good
HOST_PORT=1 succeeds
serves v2
v2="$(tag_of HEAD)"
v1="$(tag_of HEAD~1)"
same "previous" "$(id_of "$NAME:$v1")" "$(id_of "$NAME:previous")"
[ ! -e "$SERVER/app/removed-since.py" ] || fail "a removed file is still in the folder"
running="$(container)"

scenario "an image that never gets healthy: the old container is not touched"
started="$(docker container inspect -f '{{.State.StartedAt}}' "$NAME")"
commit v3 broken
fails
said "stub v3 starts with token ***"
said "nothing was changed"
serves v2
same "container" "$running" "$(container)"
same "start of the container" "$started" "$(docker container inspect -f '{{.State.StartedAt}}' "$NAME")"
dated_are "$v1" "$v2"
same "code on the server" v2 "$(cat "$SERVER/app/version")"

scenario "a failure after the swap: the old container comes back"
commit v4 good-beside
fails
said "put the old container back"
said "it answers again"
serves v2
same "container" "$running" "$(container)"
same "latest" "$(id_of "$NAME:$v2")" "$(id_of "$NAME:latest")"
same "previous" "$(id_of "$NAME:$v1")" "$(id_of "$NAME:previous")"
dated_are "$v1" "$v2"

scenario "a release that was cut off in the middle is repaired by the next one"
docker stop "$NAME" >/dev/null
docker rename "$NAME" "$NAME-old"
commit v5 crash
fails
serves v2
same "container" "$running" "$(container)"

scenario "a connection lost before the swap changes nothing, one lost during the swap lets it finish"
! "$REPO/deploy.sh" rollback 2>&1 | head -1 >"$OUT" || fail "the lost connection went unnoticed"
said "try $v1"
serves v2
same "container" "$running" "$(container)"
"$REPO/deploy.sh" rollback 2>&1 | head -2 >"$OUT" || true
said "swap"
serves v1
same "previous" "$(id_of "$NAME:$v2")" "$(id_of "$NAME:previous")"

scenario "rollback to the previous image, then to a named one"
succeeds rollback
serves v2
same "latest" "$(id_of "$NAME:$v2")" "$(id_of "$NAME:latest")"
same "previous" "$(id_of "$NAME:$v1")" "$(id_of "$NAME:previous")"
succeeds images
said "$v1  $(git -C "$REPO" rev-parse HEAD~4)  previous"
said "$v2  $(git -C "$REPO" rev-parse HEAD~3)  running"
succeeds rollback "$v1"
serves v1
fails rollback 20200101-000000-missing
said "there is no image"
serves v1

scenario "old images go, the running one, the previous one and other images stay"
image() { printf 'FROM %s\nLABEL n=%s\n' "$NAME-base" "$1" | docker build -q -t "$1" - >/dev/null; }
newer="20990101-000001-aaaaaaa 20990101-000002-aaaaaaa 20990101-000003-aaaaaaa 20990101-000004-aaaaaaa 20990101-000005-aaaaaaa"
for tag in 20200101-000000-aaaaaaa $newer keep-me; do image "$NAME:$tag"; done
image "$NAME-other:20200101-000000-aaaaaaa"
commit v6 good
succeeds
serves v6
dated_are "$v1" "$(tag_of HEAD)" $newer
id_of "$NAME:keep-me" >/dev/null
id_of "$NAME-other:20200101-000000-aaaaaaa" >/dev/null

echo "all passed"
