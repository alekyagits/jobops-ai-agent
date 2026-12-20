#!/usr/bin/env bash
# Runs the lab from start to finish, then removes everything it made.
set -euo pipefail
cd "$(dirname "$0")"

[ ! -e .lab ] || { echo "There is a lab in progress here. Clean it up first." >&2; exit 1; }
fail() { echo "FAILED: $*" >&2; exit 1; }
cleanup() {
  docker compose --profile tools down --volumes || true
  rm -rf .lab
}
trap cleanup EXIT

echo "== Start the app and the browser"
mkdir .lab
docker compose up -d --wait
python3 -m venv .lab/venv
.lab/venv/bin/pip install --quiet -r browser/requirements.txt

echo "== Browser tests"
.lab/venv/bin/pytest browser

echo "== API tests"
docker compose run --rm newman

echo "== Both fail when the app is broken"
sed 's/Text is required/Oops/' ../sample-app/app.py > .lab/broken.py
docker compose stop notes
docker compose run -d --rm --name testing-lab-broken --use-aliases \
  -v "$PWD/.lab/broken.py:/broken.py:ro" notes python /broken.py
sleep 3
broken_ok=true
if .lab/venv/bin/pytest browser -q; then broken_ok=false; fi
if docker compose run --rm newman; then broken_ok=false; fi
docker rm -f testing-lab-broken
[ "$broken_ok" = true ] || fail "the tests did not notice the broken app"
echo "Lab 5 passed"
