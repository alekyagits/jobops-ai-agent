#!/bin/sh
# Smoke test of the built image: run it the way `make up` does and check that it works.
#
# Unit tests run from source; this catches packaging gaps they cannot see (migrations or
# data files missing from the wheel, a bad CMD, missing system libraries).
#
#   1. migrate: `jobops.db upgrade head` + `jobops.watchlist sync`, exactly as compose
#   2. app: the image CMD reports healthy and /healthz answers 200 inside the network
#   3. worker: still running after 20 s, no Traceback in its logs
#
# No job board is contacted. The network is --internal (no route out), catch-up is off
# (JOBOPS_CATCH_UP=false) and every watchlist company is disabled before the worker
# starts, so even a scheduled slot that falls inside the run fetches nothing.
#
# Environment:
#   IMAGE           image to test (default jobops:dev)
#   IMAGE_TAR       optional: `docker load` this file first (CI artifact of build-image)
#   POSTGRES_IMAGE  default postgres:17-alpine
#   SMOKE_NAME      prefix for the network and containers (default smoke)
#   SMOKE_KEEP=1    leave the containers and network for inspection
set -eu

IMAGE=${IMAGE:-jobops:dev}
POSTGRES_IMAGE=${POSTGRES_IMAGE:-postgres:17-alpine}
NAME=${SMOKE_NAME:-smoke}
NET=$NAME
DB=$NAME-db
APP=$NAME-app
WORKER=$NAME-worker
CONTAINERS="$DB $NAME-migrate $APP $WORKER"
DB_USER=jobops
DB_PASSWORD=smoke-only-throwaway # gitleaks:allow - disposable smoke-test database
DATABASE_URL="postgresql://$DB_USER:$DB_PASSWORD@$DB:5432/jobops" # gitleaks:allow
REGIONS='["india", "us"]' # both, as an installation for two countries runs
WAIT_S=60
WORKER_S=20

step="setup"

log() { printf '\n== %s\n' "$*"; }

cleanup() {
  status=$?
  trap - EXIT INT TERM
  if [ "$status" -ne 0 ]; then
    printf '\n!! smoke test FAILED at step: %s\n' "$step"
    for c in $CONTAINERS; do
      if docker container inspect "$c" >/dev/null 2>&1; then
        printf '\n----- docker logs %s (%s) -----\n' "$c" \
          "$(docker inspect -f '{{.State.Status}}, exit {{.State.ExitCode}}' "$c")"
        docker logs --tail 200 "$c" 2>&1 || true
      fi
    done
    printf '\n!! smoke test FAILED at step: %s (logs above)\n' "$step"
  fi
  if [ "${SMOKE_KEEP:-0}" != 1 ]; then
    for c in $CONTAINERS; do docker rm -f "$c" >/dev/null 2>&1 || true; done
    docker network rm "$NET" >/dev/null 2>&1 || true
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

fail() {
  printf '!! %s\n' "$*" >&2
  exit 1
}

# wait_for SECONDS DESCRIPTION COMMAND...: retry COMMAND every second until it succeeds.
wait_for() {
  limit=$1
  what=$2
  shift 2
  i=0
  until "$@" >/dev/null 2>&1; do
    i=$((i + 1))
    [ "$i" -lt "$limit" ] || fail "$what: not ready after ${limit}s"
    sleep 1
  done
  printf 'ready after %ss: %s\n' "$i" "$what"
}

step="load image"
if [ -n "${IMAGE_TAR:-}" ]; then
  log "docker load -i $IMAGE_TAR"
  docker load -i "$IMAGE_TAR"
fi
docker image inspect "$IMAGE" >/dev/null 2>&1 || fail "image $IMAGE not found"

step="network"
log "network $NET (internal: no route to the internet)"
for c in $CONTAINERS; do docker rm -f "$c" >/dev/null 2>&1 || true; done
docker network rm "$NET" >/dev/null 2>&1 || true
docker network create --internal "$NET" >/dev/null

step="postgres"
log "postgres ($POSTGRES_IMAGE)"
docker run -d --name "$DB" --network "$NET" \
  -e POSTGRES_USER="$DB_USER" -e POSTGRES_PASSWORD="$DB_PASSWORD" -e POSTGRES_DB=jobops \
  "$POSTGRES_IMAGE" >/dev/null
# TCP, not the socket: during first-start init Postgres answers only on the socket.
wait_for "$WAIT_S" "postgres" \
  docker exec "$DB" pg_isready -h 127.0.0.1 -U "$DB_USER" -d jobops

step="migrate"
log "migrate (as compose runs it)"
docker run --name "$NAME-migrate" --network "$NET" -e DATABASE_URL="$DATABASE_URL" \
  -e JOBOPS_REGIONS="$REGIONS" \
  "$IMAGE" sh -c "python -m jobops.db upgrade head && python -m jobops.watchlist sync" \
  || fail "migrate exited with an error"

step="app"
log "app (image CMD)"
docker run -d --name "$APP" --network "$NET" -e DATABASE_URL="$DATABASE_URL" \
  -e JOBOPS_REGIONS="$REGIONS" "$IMAGE" >/dev/null
healthy() {
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$APP")" = healthy ]
}
wait_for "$WAIT_S" "app healthcheck" healthy
code=$(docker run --rm --network "$NET" "$IMAGE" python -c "
import urllib.request
print(urllib.request.urlopen('http://$APP:8000/healthz', timeout=5).status)")
[ "$code" = 200 ] || fail "GET /healthz answered $code, expected 200"
echo "GET http://$APP:8000/healthz -> $code"
if docker logs "$APP" 2>&1 | grep -q Traceback; then
  fail "app logs contain a Traceback"
fi

step="worker"
log "worker (no OTLP endpoint, catch-up off, nothing to fetch)"
docker exec "$DB" psql -q -U "$DB_USER" -d jobops -c "UPDATE company SET watchlist = false"
docker run -d --name "$WORKER" --network "$NET" \
  -e DATABASE_URL="$DATABASE_URL" -e JOBOPS_CATCH_UP=false \
  -e JOBOPS_REGIONS="$REGIONS" \
  "$IMAGE" python -m jobops.worker >/dev/null
sleep "$WORKER_S"
[ "$(docker inspect -f '{{.State.Running}}' "$WORKER")" = true ] \
  || fail "worker stopped within ${WORKER_S}s"
if docker logs "$WORKER" 2>&1 | grep -q Traceback; then
  fail "worker logs contain a Traceback"
fi
echo "worker running after ${WORKER_S}s, no Traceback"

step="done"
log "smoke test passed: migrate, app and worker all run from $IMAGE"
