#!/usr/bin/env bash
# Runs the lab from start to finish, then removes everything it made.
set -euo pipefail
cd "$(dirname "$0")"

./setup.sh
compose() { docker compose --env-file .lab/jenkins.env "$@"; }
fail() { echo "FAILED: $*" >&2; compose logs --tail 50 jenkins >&2 || true; exit 1; }
cleanup() {
  compose down --volumes --rmi local || true
  rm -rf .lab
}
trap cleanup EXIT

url=http://localhost:8088
password="$(cut -d= -f2 .lab/jenkins.env)"
api() { curl -fsS -b .lab/cookies -c .lab/cookies -u "admin:$password" "$@"; }

start_build() {
  local crumb
  crumb="$(api "$url/crumbIssuer/api/json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["crumb"])')"
  api -X POST -H "Jenkins-Crumb: $crumb" "$url/job/notes-app/build"
}

# Wait until build number $1 ends, and check that its result is $2.
expect_build() {
  local result=""
  for _ in $(seq 120); do
    result="$(api "$url/job/notes-app/$1/api/json" 2>/dev/null |
      python3 -c 'import json,sys; print(json.load(sys.stdin)["result"] or "")' 2>/dev/null || true)"
    [ -n "$result" ] && break
    sleep 2
  done
  echo "Build $1: ${result:-none}"
  [ "$result" = "$2" ] && return
  api "$url/job/notes-app/$1/consoleText" | tail -40 || true
  fail "build $1 should be $2"
}

echo "== Start Jenkins and the git server"
compose up -d --build
git -C .lab/notes-app push --quiet -u origin main
for _ in $(seq 90); do
  api "$url/job/notes-app/api/json" >/dev/null 2>&1 && break
  sleep 2
done
api "$url/job/notes-app/api/json" >/dev/null || fail "Jenkins did not start"
[ "$(curl -s -o /dev/null -w '%{http_code}' "$url/")" = 403 ] || fail "Jenkins is open without a login"

echo "== A good build"
start_build
expect_build 1 SUCCESS
api -o .lab/notes-app.tar.gz "$url/job/notes-app/1/artifact/dist/notes-app-1.tar.gz"
tar -tzf .lab/notes-app.tar.gz | grep -x app.py
api "$url/job/notes-app/1/testReport/api/json?tree=passCount,failCount" | grep '"failCount":0'

echo "== A commit that breaks a test"
cd .lab/notes-app
sed -i.bak 's/"status": "ok"/"status": "broken"/' app.py && rm app.py.bak
git commit --quiet -am "Break the health check"
git push --quiet
cd ../..
# No start_build here: the pipeline finds new commits by itself, within a minute.
expect_build 2 FAILURE
if api -o /dev/null "$url/job/notes-app/2/artifact/dist/notes-app-2.tar.gz" 2>/dev/null; then
  fail "a broken build should not make a package"
fi

echo "== Revert it"
git -C .lab/notes-app revert --no-edit HEAD
git -C .lab/notes-app push --quiet
expect_build 3 SUCCESS
echo "Lab 3 passed"
