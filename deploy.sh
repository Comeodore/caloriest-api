#!/usr/bin/env bash
set -euo pipefail

HOST="${HOST:-root@YOUR_HOST}"
SSH_PORT="${SSH_PORT:-22}"
REMOTE_DIR="${REMOTE_DIR:-/root/caloriest-api}"
OLD_DIR="${OLD_DIR:-/root/TKProxy}"
IMAGE="${IMAGE:-caloriest-api}"
CONTAINER="${CONTAINER:-caloriest-api}"
OLD_CONTAINER="${OLD_CONTAINER:-tk-proxy}"

ssh_do() { ssh -p "$SSH_PORT" "$HOST" "$@"; }

echo "==> ensure remote dir + migrate .env from old dir (once)"
ssh_do "mkdir -p $REMOTE_DIR"
ssh_do "[ -f $REMOTE_DIR/.env ] || { [ -f $OLD_DIR/.env ] && cp $OLD_DIR/.env $REMOTE_DIR/.env && echo 'migrated .env from $OLD_DIR'; } || true"

echo "==> rsync code -> $REMOTE_DIR (preserving remote .env)"
rsync -az --delete -e "ssh -p $SSH_PORT" \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' --exclude '.env' \
  ./ "$HOST:$REMOTE_DIR/"

echo "==> detect current published host port (reuse it so routing is unchanged)"
HOSTPORT="$(ssh_do "docker port $OLD_CONTAINER 9999/tcp 2>/dev/null || docker port $CONTAINER 9999/tcp 2>/dev/null" | sed 's/.*://' | head -1 || true)"
HOSTPORT="${HOSTPORT:-9999}"
echo "    host port = $HOSTPORT"

echo "==> build + recreate container as '$CONTAINER'"
ssh_do "cd $REMOTE_DIR && docker build -t $IMAGE . \
  && docker rm -f $OLD_CONTAINER 2>/dev/null || true \
  && docker rm -f $CONTAINER 2>/dev/null || true \
  && docker run -d --name $CONTAINER --restart unless-stopped \
       --env-file $REMOTE_DIR/.env -p $HOSTPORT:9999 $IMAGE \
  && docker ps --filter name=$CONTAINER"

echo "==> health check"
sleep 3
ssh_do "curl -fsS http://localhost:$HOSTPORT/healthz && echo"
echo "==> done. Old dir $OLD_DIR left intact — remove it manually once verified."
