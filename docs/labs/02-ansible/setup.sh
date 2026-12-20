#!/usr/bin/env bash
# Makes the SSH key, the vault password and the encrypted secret. All stay on this computer.
set -euo pipefail
cd "$(dirname "$0")"

if [ -e .lab ]; then
  echo ".lab exists already: this lab is set up. Clean it up first to start again." >&2
  exit 1
fi
umask 077
mkdir .lab
ssh-keygen -q -t ed25519 -N "" -C ansible-lab -f .lab/id_ed25519
openssl rand -hex 24 > .lab/vault-pass
echo "vault_api_token: $(openssl rand -hex 24)" | ansible-vault encrypt --output group_vars/web/vault.yml
