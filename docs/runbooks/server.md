# Runbook: Set up the server, or build it again from nothing

- **Applies to:** the Oracle Cloud server, `deploy/server-init.yaml`
- **Last checked:** 2026-12-25 (JOB-94)

## Symptoms

- There is no server yet, or the old one is gone and must be replaced.
- `ssh` to the server is refused or times out.
- Oracle says the server was stopped, disabled or reclaimed.

## Check

From your computer, with the server's public IP address:

```sh
ssh -i ~/.ssh/jobops_server ubuntu@SERVER_IP jobops-server-check
```

| What you see | Cause | Fix |
| --- | --- | --- |
| Every line says `ok` | The server is fine | Look at JobOps itself: [local-stack](local-stack.md) |
| A line says `FAILED` | That part of the set-up is missing | `ssh` in and run `sudo jobops-setup`; it is safe to repeat |
| `jobops-server-check: command not found` | The set-up file was not pasted, or is still running | `cloud-init status --wait`, then `sudo tail -50 /var/log/cloud-init-output.log` |
| `Permission denied (publickey)` | Another key, or not the user `ubuntu` | Use the key whose public half was pasted when the server was created |
| It times out | The server is stopped, or its address changed | Look at the instance in the Oracle console |

## Fix

### 1. Make the SSH key, once

On your computer. Choose a passphrase when it asks:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/jobops_server -C jobops-server
```

`jobops_server.pub` is for Oracle. `jobops_server` never leaves your computer: without it nobody
gets in, you included, so keep a copy in your password manager.

### 2. Create the account, once

Sign up at https://signup.cloud.oracle.com. Oracle asks for a card to check who you are. **The home
region cannot be changed later**, and free servers exist only there.

### 3. Create the server

In the console: **Compute**, **Instances**, **Create instance**. Names on the page change now and
then; what matters is this:

| Setting | Value |
| --- | --- |
| Image | Canonical Ubuntu 24.04 (not Minimal) |
| Shape | Ampere, `VM.Standard.A1.Flex`, **2 OCPUs and 12 GB**, marked Always Free-eligible |
| Network | A new network with a public subnet, and a public IPv4 address |
| SSH keys | Paste public key: the content of `jobops_server.pub` |
| Boot volume | 100 GB (200 GB in total is free) |
| Advanced options, Management, Cloud-init script | Paste all of `deploy/server-init.yaml` |

A new account's trial allows bigger servers. Do not make one: above the free size it is stopped
when the trial ends. When it says **Out of capacity**, try another availability domain, or try again
at another time of day.

Do not open more ports in the network's security list. Only port 22 is open, and JobOps needs no
other: its pages stay private to the server.

### 4. Let it finish

The first boot takes 5 to 10 minutes. Then run the command under **Check**.

### Keep it

- **Oracle takes back idle free servers.** One counts as idle when for 7 days its CPU (95th
  percentile), its network and, on this shape, its memory are all below 20%. JobOps is quiet most
  of the day, so watch the memory line. Changing the account to Pay As You Go is the usual way
  out, and then anything above the free limits costs money: set a budget alert first.
- **Never use `ufw` on it.** Oracle warns that it can keep the server from booting.
- **Security updates** install every day, with a restart at 04:00 when one needs it. Docker's own
  updates are not among them: `sudo apt update && sudo apt upgrade` once a month.
- Anyone who can sign in as `ubuntu` controls the whole server. There is one key; do not share it.

### Build it again

1. In the console, terminate the old instance if it still exists. Its disk goes with it.
2. Do step 3 with the same key, then step 4.
3. `ssh-keygen -R SERVER_IP` if the address is the old one, since the new server has a new identity.
4. Put the data back: [backup](backup.md).

## Verify

`jobops-server-check` says `ok` on every line. A sign-in without the key is refused:

```sh
ssh -o PubkeyAuthentication=no ubuntu@SERVER_IP     # Permission denied (publickey)
```

## Related

- [Back up and restore](backup.md)
- Oracle: [Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm),
  [best practices for servers](https://docs.oracle.com/en-us/iaas/Content/Compute/References/bestpracticescompute.htm)
- Code: `deploy/server-init.yaml`, `compose.prod.yaml`.
