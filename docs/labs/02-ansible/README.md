# Lab 2: Ansible

- **Cost:** free. The servers are containers on your laptop.
- **Time:** about 3 hours
- **You need:** Docker, [uv](https://docs.astral.sh/uv/), an SSH client, and free ports 8080
  and 2221 to 2223. On Windows, run Ansible inside WSL 2.
- **Last checked:** not yet

## What you will build

Two web servers behind a load balancer, set up over SSH by one playbook. Running it again
changes nothing, and it repairs changes that someone made by hand.

```text
 localhost:8080 -> lb1 (nginx) -> web1 (nginx)
                              \-> web2 (nginx)
```

The servers are Ubuntu containers that run SSH, so Ansible treats them like small virtual
machines. One difference: they have no systemd, so nginx does not start by itself when a
container restarts. Run the playbook again after a restart.

## Setup

```sh
uv tool install --python 3.13 ansible-core==2.22.1
ansible --version
./setup.sh
```

[`setup.sh`](setup.sh) makes an SSH key, a vault password and an encrypted secret. Read it
before you run it. Git ignores all three files.

Start the servers:

```sh
export LAB_PUBLIC_KEY="$(cat .lab/id_ed25519.pub)"
docker compose up -d --build
```

## Steps

### 1. Reach the servers

```sh
ansible-inventory --graph
ansible all -m ansible.builtin.ping
ansible web -a "uptime"
```

[`inventory.yml`](inventory.yml) lists the servers in two groups, `web` and `lb`. The ping
module logs in over SSH and runs Python there; it is not a network ping. Nothing of Ansible is
installed on the servers.

### 2. Read the playbook

| File | What it holds |
| --- | --- |
| [`site.yml`](site.yml) | Three plays: which roles run on which group |
| [`roles/common/`](roles/common/) | Packages and a login message, for every server |
| [`roles/web/`](roles/web/) | The page, the nginx site and a secret settings file |
| [`roles/lb/`](roles/lb/) | The load balancer, built from the `web` group |
| [`group_vars/web/`](group_vars/web/) | Variables for the web servers |

Look for two things. The template `lb.conf.j2` loops over `groups['web']`, so a new web server
joins the load balancer without another edit. And the tasks that write an nginx site `notify` a
**handler**, which reloads nginx once at the end of the play, only if the file changed.

### 3. Run it, twice

```sh
ansible-playbook site.yml
ansible-playbook site.yml
```

The first run reports `changed` tasks. The second must show `changed=0` for every server: the
tasks describe a state, and the state is already there. This is called **idempotence**.

Reload <http://localhost:8080> a few times. The answers alternate between web1 and web2.

### 4. Change a variable

Edit `page_message` in `group_vars/web/main.yml`, preview the change, then apply it:

```sh
ansible-playbook site.yml --check --diff
ansible-playbook site.yml
```

`--check` changes nothing and `--diff` shows the lines that would change. `serial: 1` in the web
play updates one server at a time, so the other one keeps answering.

### 5. Repair a change made by hand

```sh
docker compose exec web1 sh -c 'echo broken > /var/www/html/index.html'
ansible-playbook site.yml --check --diff --limit web1
ansible-playbook site.yml --limit web1
```

### 6. Work with the secret

```sh
head -3 group_vars/web/vault.yml
ansible-vault view group_vars/web/vault.yml
ansible-vault edit group_vars/web/vault.yml
```

The file is encrypted, so a team can commit it. The password in `.lab/vault-pass` must never be
committed. On the server the secret lands in `/etc/lab-app.env`, which only root can read, and
`no_log: true` keeps it out of Ansible's output.

### 7. Stop a server

```sh
docker compose stop web1
curl -s localhost:8080 | grep Served
```

The load balancer skips the dead server. Bring it back with `docker compose start web1` and run
the playbook again.

## Check the result

| Command | Expected |
| --- | --- |
| `ansible all -m ansible.builtin.ping` | `SUCCESS` for web1, web2 and lb1 |
| `for i in 1 2 3 4; do curl -s localhost:8080 \| grep Served; done` | Both web1 and web2 |
| `ansible-playbook site.yml` (again) | `changed=0` for every server |
| `docker compose exec web1 stat -c %a /etc/lab-app.env` | `600` |

## Clean up

```sh
docker compose down --volumes --rmi local
rm -rf .lab group_vars/web/vault.yml
uv tool uninstall ansible-core       # only if you no longer need Ansible
```

## Try it yourself

1. Add `web3` to `compose.yaml` and the inventory, and bring it into the load balancer with one
   playbook run.
2. Add tags, so that `--tags page` updates only the page.
3. Add a task that requests `/healthz` after the reload and stops the rolling update if it fails.

## Interview questions

1. **What does idempotent mean, and how did you show it?** Running again gives the same state. The
   second run reported `changed=0`. Mention that `command` and `shell` tasks need `changed_when`
   or `creates` to behave this way.
2. **What is a handler?** A task that runs only when another task notifies it, once, at the end
   of the play. Here it reloads nginx when its site file changes.
3. **How do you keep secrets out of git?** Encrypt them with Ansible Vault and keep the vault
   password elsewhere, or read them from a secret manager. Use `no_log` and strict file modes.
4. **How did you update without downtime?** `serial: 1` behind a load balancer. A health check
   after each server stops a bad update early.
5. **How is Ansible different from Terraform?** Terraform creates infrastructure and tracks it in
   state. Ansible configures existing servers over SSH, without agent or state file. Teams often
   use both.
