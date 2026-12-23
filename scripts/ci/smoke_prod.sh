#!/bin/sh
# Starts the production stack (compose.yaml + compose.prod.yaml) as a server would, and checks
# that every service becomes healthy (JOB-93).
#
# smoke.sh tests the image alone; this also tests the files a server uses. It has its own
# project name, so its containers, network and volumes are never those of a running stack. No
# port is opened, and its network has no route to the internet, so no job board is contacted.
#
# Environment:
#   IMAGE         image to test (default jobops:dev)
#   SMOKE_KEEP=1  leave the stack for inspection
set -eu

export JOBOPS_IMAGE="${IMAGE:-jobops:dev}"
PROJECT=jobops-smoke-prod

compose() {
  docker compose --project-name "$PROJECT" --env-file scripts/ci/smoke.env \
    --file compose.yaml --file compose.prod.yaml --file scripts/ci/compose.smoke.yaml "$@"
}

cleanup() {
  status=$?
  trap - EXIT INT TERM
  if [ "$status" -ne 0 ]; then
    compose ps --all || true
    compose logs --tail 100 app worker migrate db || true
    printf '\n!! production smoke test FAILED (logs above)\n'
  fi
  [ "${SMOKE_KEEP:-0}" = 1 ] || compose down --volumes --timeout 5 >/dev/null 2>&1 || true
  exit "$status"
}

docker image inspect "$JOBOPS_IMAGE" >/dev/null 2>&1 || {
  echo "!! image $JOBOPS_IMAGE not found: build it first" >&2
  exit 1
}
trap cleanup EXIT
trap 'exit 130' INT TERM

compose down --volumes --timeout 5 >/dev/null 2>&1 || true
echo "== starting the production stack with $JOBOPS_IMAGE"
compose up --detach --wait --wait-timeout 240

code=$(compose exec -T app python -c "
import urllib.request
print(urllib.request.urlopen('http://127.0.0.1:8000/', timeout=10).status)")
[ "$code" = 200 ] || { echo "!! the job list answered $code" >&2; exit 1; }
echo "job list -> $code"

compose exec -T worker python -m jobops.worker_health
if compose logs app worker 2>&1 | grep -q Traceback; then
  echo "!! a Traceback in the logs" >&2
  exit 1
fi
echo "== production smoke test passed on $(docker image inspect -f '{{.Architecture}}' "$JOBOPS_IMAGE")"
