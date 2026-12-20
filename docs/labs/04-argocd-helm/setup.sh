#!/usr/bin/env bash
# Makes the cluster with Argo CD and a git server, and a git repository with the chart.
set -euo pipefail
cd "$(dirname "$0")"

if [ -e .lab ]; then
  echo ".lab exists already: this lab is set up. Clean it up first to start again." >&2
  exit 1
fi
umask 077
mkdir .lab
openssl rand -hex 12 > .lab/git-password

kind create cluster --name argocd-lab
k() { kubectl --context kind-argocd-lab "$@"; }

k create namespace argocd
# Server-side, because some of these definitions are too big for a normal apply.
k apply -n argocd --server-side -f https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.7/manifests/install.yaml
k apply -f cluster/gitea.yaml
k -n git rollout status deployment/gitea --timeout=300s
k -n argocd rollout status deployment/argocd-server --timeout=300s
k -n argocd rollout status deployment/argocd-repo-server --timeout=300s
k -n argocd rollout status statefulset/argocd-application-controller --timeout=300s
k -n git exec deployment/gitea -- gitea admin user create --username lab \
  --email lab@example.com --password "$(cat .lab/git-password)" --must-change-password=false

mkdir .lab/hello
cp -R chart .lab/hello/
cd .lab/hello
git init --quiet --initial-branch=main
git config user.name "Lab User"
git config user.email lab@example.com
# The lab's own repository: do not run hooks set up for other repositories.
git config core.hooksPath .git/hooks
git remote add origin http://lab@localhost:3300/lab/hello.git
# Read the password from the file next to this folder instead of asking for it.
git config credential.helper '!f() { echo "password=$(cat ../git-password)"; }; f'
git add .
git commit --quiet -m "Add the hello chart"
