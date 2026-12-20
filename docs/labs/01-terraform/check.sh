#!/usr/bin/env bash
# Runs the lab from start to finish, then removes everything it made.
set -euo pipefail
cd "$(dirname "$0")"

if [ -e terraform.tfstate ]; then
  echo "There is a lab in progress here. Clean it up first (see README.md)." >&2
  exit 1
fi
fail() { echo "FAILED: $*" >&2; exit 1; }
cleanup() {
  terraform destroy -auto-approve -input=false >/dev/null || true
  rm -rf .terraform .terraform.lock.hcl terraform.tfstate terraform.tfstate.backup
}
trap cleanup EXIT

echo "== Format, validate and test"
terraform init -input=false
terraform fmt -check -recursive
terraform validate
terraform test

echo "== Apply"
terraform apply -auto-approve -input=false
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 http://localhost:8081 | grep "Served by blue"
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 http://localhost:8082 | grep "Served by green"
docker exec tf-lab-db pg_isready -U lab
terraform plan -detailed-exitcode -input=false >/dev/null || fail "a second plan should have no changes"

echo "== Change a variable"
terraform apply -auto-approve -input=false -var 'message=Changed by a variable'
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 http://localhost:8081 | grep "Changed by a variable"

echo "== Drift: delete a container by hand, and let Terraform repair it"
docker rm -f tf-lab-web-blue
code=0
terraform plan -detailed-exitcode -input=false -var 'message=Changed by a variable' || code=$?
[ "$code" -eq 2 ] || fail "the plan should show a change (exit code 2), got $code"
terraform apply -auto-approve -input=false -var 'message=Changed by a variable'
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 http://localhost:8081 | grep "Served by blue"

echo "== Destroy"
terraform destroy -auto-approve -input=false
[ -z "$(docker ps -aq --filter name=tf-lab)" ] || fail "containers are left over"
echo "Lab 1 passed"
