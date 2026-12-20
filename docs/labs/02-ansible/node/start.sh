#!/usr/bin/env bash
# Let the lab's public key in, then run the SSH server.
set -euo pipefail
install -d -m 700 -o ansible -g ansible /home/ansible/.ssh
echo "$LAB_PUBLIC_KEY" > /home/ansible/.ssh/authorized_keys
chown ansible:ansible /home/ansible/.ssh/authorized_keys
chmod 600 /home/ansible/.ssh/authorized_keys
exec /usr/sbin/sshd -D -e
