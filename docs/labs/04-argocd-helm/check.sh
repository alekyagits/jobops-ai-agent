#!/usr/bin/env bash
# Runs the lab from start to finish, then removes everything it made.
set -euo pipefail
cd "$(dirname "$0")"

[ ! -e .lab ] || { echo "There is a lab in progress here. Clean it up first." >&2; exit 1; }
k() { kubectl --context kind-argocd-lab "$@"; }
fail() {
  echo "FAILED: $*" >&2
  k get applications,pods -A >&2 || true
  k -n argocd get applications -o yaml | grep -A5 -i message >&2 || true
  exit 1
}
forward=""
cleanup() {
  [ -z "$forward" ] || kill "$forward" || true
  kind delete cluster --name argocd-lab || true
  rm -rf .lab
}
trap cleanup EXIT

# Try a command every 2 seconds until it works, for up to 4 minutes.
until_ok() {
  local what="$1"; shift
  for _ in $(seq 120); do "$@" >/dev/null 2>&1 && return; sleep 2; done
  fail "$what"
}
page_says() { k -n "$1" exec "deployment/$1" -- wget -qO- http://127.0.0.1:8080 | grep -F "$2"; }
field_is() { [ "$(k -n "$1" get "$2" -o "jsonpath=$3")" = "$4" ]; }
refresh() { k -n argocd annotate application --all argocd.argoproj.io/refresh=normal --overwrite; }

echo "== Check the chart"
helm lint chart
helm template hello-prod chart -f chart/values-prod.yaml | grep "replicas: 2"

echo "== Cluster, Argo CD and git server"
./setup.sh
k -n git port-forward service/gitea 3300:3000 >/dev/null &
forward=$!
until_ok "the git server does not answer" curl -fsS http://localhost:3300/api/healthz
git -C .lab/hello push --quiet -u origin main

echo "== Dev deploys by itself, prod waits"
k apply -f argocd/
until_ok "dev was not deployed" page_says hello-dev "Hello from dev"
until_ok "dev is not healthy" field_is argocd application/hello-dev '{.status.health.status}' Healthy
until_ok "prod should be out of sync" field_is argocd application/hello-prod '{.status.sync.status}' OutOfSync
if k get namespace hello-prod 2>/dev/null; then fail "prod was deployed without a sync"; fi
# The web page copies the sync options from the application. Here they have to be given.
k -n argocd patch application hello-prod --type merge \
  -p '{"operation": {"sync": {"syncOptions": ["CreateNamespace=true"]}}}'
until_ok "prod was not deployed" page_says hello-prod "Hello from prod"
until_ok "prod should have 2 pods" field_is hello-prod deployment/hello-prod '{.status.readyReplicas}' 2

echo "== A change by hand is undone"
k -n hello-dev scale deployment/hello-dev --replicas=3
until_ok "self-heal did not undo the change" field_is hello-dev deployment/hello-dev '{.spec.replicas}' 1

echo "== A change in git is deployed"
echo 'message: Hello again from dev' > .lab/hello/chart/values-dev.yaml
git -C .lab/hello commit --quiet -am "Change the dev message"
git -C .lab/hello push --quiet
refresh
until_ok "the new message was not deployed" page_says hello-dev "Hello again from dev"

echo "== A bad release, and the way back"
printf 'image:\n  tag: does-not-exist\n' >> .lab/hello/chart/values-dev.yaml
git -C .lab/hello commit --quiet -am "Use an image that does not exist"
git -C .lab/hello push --quiet
refresh
image='{.spec.template.spec.containers[0].image}'
until_ok "the bad image was not rolled out" \
  field_is hello-dev deployment/hello-dev "$image" nginxinc/nginx-unprivileged:does-not-exist
page_says hello-dev "Hello again from dev" || fail "the old pod should still answer"
git -C .lab/hello revert --no-edit HEAD
git -C .lab/hello push --quiet
refresh
until_ok "the revert was not deployed" \
  field_is hello-dev deployment/hello-dev "$image" nginxinc/nginx-unprivileged:1.29-alpine
until_ok "dev is not healthy again" field_is argocd application/hello-dev '{.status.health.status}' Healthy
echo "Lab 4 passed"
