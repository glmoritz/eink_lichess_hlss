#!/usr/bin/env bash
# Deploy the chess HLSS to pfsense: push main, pull it on the host, rebuild the
# image and restart the container, then check that it answers.
#
#   deploy/deploy.sh                 # deploy what is committed
#   deploy/deploy.sh -m "message"    # commit every change first, then deploy
#
# The host's `docker compose build` fails (bake needs --allow=network.host), so
# the image is built with `docker build --network host`. Migrations run from the
# new image just before the restart, while the old code still serves: they must
# only add things the old code can ignore.
set -euo pipefail

HOST=pfsense
DIR=/mnt/nvmepool/docker/eink/hlss
IMAGE=eink-hlss:debug
CONTAINER=eink-hlss

cd "$(git rev-parse --show-toplevel)"

msg=""
if [[ "${1:-}" == "-m" ]]; then
    msg="${2:?usage: deploy/deploy.sh [-m message]}"
fi

if [[ -n "$(git status --porcelain)" ]]; then
    if [[ -z "$msg" ]]; then
        echo "Uncommitted changes:" >&2
        git status --short >&2
        echo "Commit them, or pass -m \"message\" to commit everything." >&2
        exit 1
    fi
    git add -A
    git commit -m "$msg"
fi

branch=$(git rev-parse --abbrev-ref HEAD)
if [[ "$branch" != "main" ]]; then
    echo "On $branch, not main: the host deploys main." >&2
    exit 1
fi

git push origin main
want=$(git rev-parse --short HEAD)
echo "Deploying $want to $HOST"

ssh "$HOST" bash -s -- "$DIR" "$IMAGE" "$CONTAINER" "$want" <<'REMOTE'
set -euo pipefail
dir=$1 image=$2 container=$3 want=$4
cd "$dir"
git pull --ff-only
have=$(git rev-parse --short HEAD)
[[ "$have" == "$want" ]] || { echo "host is at $have, expected $want" >&2; exit 1; }
docker tag "$image" "${image%%:*}:rollback" 2>/dev/null || true
docker build -q --network host -f deploy/Dockerfile -t "$image" .
docker run --rm --network "container:$container" --env-file .env "$image" alembic upgrade head
docker compose -f deploy/compose.yml up -d --no-build
for _ in $(seq 1 30); do
    if docker exec "$container" python -c \
        "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=2)" \
        2>/dev/null; then
        echo "$container is up on $have"
        exit 0
    fi
    sleep 2
done
echo "$container did not answer /health; logs:" >&2
docker logs --tail 40 "$container" >&2
echo "Roll back: docker tag ${image%%:*}:rollback $image && docker compose -f deploy/compose.yml up -d --no-build" >&2
exit 1
REMOTE
