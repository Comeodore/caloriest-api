#!/usr/bin/env bash
set -euo pipefail

HOST="${HOST:-root@YOUR_HOST}"
SSH_PORT="${SSH_PORT:-22}"
REMOTE_DIR="${REMOTE_DIR:-/root/caloriest-api}"
OLD_DIR="${OLD_DIR:-/root/TKProxy}"
IMAGE="${IMAGE:-caloriest-api}"
CONTAINER="${CONTAINER:-caloriest-api}"

ssh_do() { ssh -p "$SSH_PORT" "$HOST" "$@"; }

echo "==> ensure remote dir + migrate secrets (.env, firebase-adc.json) from $OLD_DIR once"
ssh_do "mkdir -p $REMOTE_DIR"
ssh_do "[ -f $REMOTE_DIR/.env ]              || cp $OLD_DIR/.env              $REMOTE_DIR/.env"
ssh_do "[ -f $REMOTE_DIR/firebase-adc.json ] || cp $OLD_DIR/firebase-adc.json $REMOTE_DIR/firebase-adc.json"

echo "==> rsync code -> $REMOTE_DIR (secrets & vcs excluded)"
rsync -az --delete -e "ssh -p $SSH_PORT" \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
  --exclude '.env' --exclude 'firebase-adc.json' \
  ./ "$HOST:$REMOTE_DIR/"

echo "==> detect current published host port (reuse it so routing is unchanged)"
HOSTPORT="$(ssh_do "docker port $CONTAINER 9999/tcp 2>/dev/null" | sed 's/.*://' | head -1 || true)"
HOSTPORT="${HOSTPORT:-9995}"
echo "    host port = $HOSTPORT"

echo "==> tag current image as :prev for rollback, then build :latest"
ssh_do "docker image inspect $IMAGE:latest >/dev/null 2>&1 && docker tag $IMAGE:latest $IMAGE:prev || true"
ssh_do "cd $REMOTE_DIR && docker build -t $IMAGE:latest ."

echo "==> recreate container '$CONTAINER'"
ssh_do "docker rm -f $CONTAINER 2>/dev/null || true; \
  docker run -d --name $CONTAINER --restart unless-stopped \
    --env-file $REMOTE_DIR/.env \
    -v $REMOTE_DIR/firebase-adc.json:/app/firebase-adc.json:ro \
    -p $HOSTPORT:9999 $IMAGE:latest && \
  docker ps --filter name=$CONTAINER --format '{{.Names}} {{.Status}} {{.Ports}}'"

echo "==> health check"
sleep 4
ssh_do "curl -fsS http://localhost:$HOSTPORT/healthz && echo"
echo "==> deployed. Rollback: docker tag $IMAGE:prev $IMAGE:latest && re-run recreate."
echo "==> old dir $OLD_DIR left intact — remove manually once verified."
