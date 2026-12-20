#!/usr/bin/env bash
# Makes the admin password, and a git repository with the sample app and its Jenkinsfile.
set -euo pipefail
cd "$(dirname "$0")"

if [ -e .lab ]; then
  echo ".lab exists already: this lab is set up. Clean it up first to start again." >&2
  exit 1
fi
umask 077
mkdir .lab
echo "JENKINS_ADMIN_PASSWORD=$(openssl rand -hex 12)" > .lab/jenkins.env

mkdir .lab/notes-app
cp ../sample-app/app.py ../sample-app/test_app.py Jenkinsfile .lab/notes-app/
cd .lab/notes-app
git init --quiet --initial-branch=main
git config user.name "Lab User"
git config user.email lab@example.com
# The lab's own repository: do not run hooks set up for other repositories.
git config core.hooksPath .git/hooks
git remote add origin git://localhost:9418/notes-app.git
git add .
git commit --quiet -m "Add the notes app and its pipeline"
