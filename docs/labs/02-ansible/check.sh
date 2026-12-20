#!/usr/bin/env bash
# Runs the lab from start to finish, then removes everything it made.
set -euo pipefail
cd "$(dirname "$0")"

./setup.sh
fail() { echo "FAILED: $*" >&2; exit 1; }
cleanup() {
  docker compose down --volumes --rmi local || true
  rm -rf .lab group_vars/web/vault.yml
}
trap cleanup EXIT

echo "== Start the servers"
LAB_PUBLIC_KEY="$(cat .lab/id_ed25519.pub)"
export LAB_PUBLIC_KEY
docker compose up -d --build
for _ in $(seq 30); do
  ansible all -m ansible.builtin.ping && break
  sleep 1
done
ansible all -m ansible.builtin.ping

echo "== Run the playbook"
head -1 group_vars/web/vault.yml | grep -F '$ANSIBLE_VAULT'
ansible-playbook site.yml --syntax-check
ansible-playbook site.yml
pages="$(for _ in $(seq 6); do curl -fsS --retry 5 --retry-all-errors localhost:8080; done)"
grep "Served by web1" <<<"$pages" || fail "web1 did not answer"
grep "Served by web2" <<<"$pages" || fail "web2 did not answer"
[ "$(docker compose exec -T web1 stat -c %a /etc/lab-app.env)" = 600 ] || fail "secret file mode"

echo "== A second run changes nothing"
ansible-playbook site.yml | tee .lab/second-run.txt
if grep -E 'changed=[1-9]' .lab/second-run.txt; then fail "the second run changed something"; fi

echo "== Repair a change made by hand"
docker compose exec -T web1 sh -c 'echo broken > /var/www/html/index.html'
ansible-playbook site.yml --check --diff --limit web1 | grep -- "-broken"
ansible-playbook site.yml --limit web1
docker compose exec -T web1 curl -fsS localhost | grep "Served by web1"

echo "== One web server down"
docker compose stop web1
for _ in 1 2 3 4; do curl -fsS localhost:8080 | grep "Served by web2"; done
echo "Lab 2 passed"
