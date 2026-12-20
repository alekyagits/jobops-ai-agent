# Lab 1: Terraform

- **Cost:** free. Everything runs in Docker on your laptop; no cloud account is used.
- **Time:** about 3 hours
- **You need:** Docker, [Terraform](https://developer.hashicorp.com/terraform/install) 1.10 or
  newer, and free ports 8081 and 8082
- **Last checked:** not yet

## What you will build

Two web servers and a PostgreSQL database on a private network, all described in code. You
then change them, break them by hand, and let Terraform repair them.

The Docker provider stands in for a cloud. The way of working (providers, plan, apply, state,
modules) is the same with AWS or Azure; only the resource types change.

```text
                 network tf-lab
 localhost:8081 -> web-blue
 localhost:8082 -> web-green
                   db (password generated, data in a volume)
```

## Setup

```sh
terraform version
docker info
```

Terraform has to find Docker. If you use Colima or Docker Desktop, point it there (once per
terminal):

```sh
export DOCKER_HOST="$(docker context inspect --format '{{.Endpoints.docker.Host}}')"
```

## Steps

### 1. Read the code

| File | What it holds |
| --- | --- |
| [`versions.tf`](versions.tf) | The Terraform and provider versions this code accepts |
| [`variables.tf`](variables.tf) | Inputs, with defaults and one validation rule |
| [`main.tf`](main.tf) | The network, the database, and one `web` module per server |
| [`modules/web/`](modules/web/) | A reusable web server |
| [`outputs.tf`](outputs.tf) | Values shown after an apply |

`main.tf` never says what to create first. Terraform works out the order from the references:
the database uses `docker_network.lab.name`, so the network is made before it.

### 2. Initialise

```sh
terraform init
terraform fmt -check -recursive
terraform validate
```

`init` downloads the providers into `.terraform/` and writes `.terraform.lock.hcl`, which pins
their exact versions. In a real project you commit the lock file, so everyone gets the same
providers. (This repo ignores it, because each reader runs their own `init`.)

### 3. Plan, then apply

```sh
terraform plan
terraform apply
```

Read the plan before you type `yes`: `+` means create, `~` change in place, `-/+` replace and
`-` destroy. The database password shows as `(sensitive value)`.

Open <http://localhost:8081> and <http://localhost:8082>.

### 4. Look at the state

```sh
terraform state list
terraform state show docker_network.lab
terraform output
terraform output -raw db_password
```

The state file maps your code to the real things. Now look for the password in it:

```sh
grep -c '"result"' terraform.tfstate
```

`sensitive` only hides a value on screen. In the state it is **plain text**, which is why teams
keep state in an encrypted remote backend with limited access, never in git.

### 5. Change something

```sh
terraform apply -var 'message=Changed by a variable'
```

The plan says the web containers must be **replaced** (`-/+`), and that the database is not
touched. Reload the page to see the new text.

Next, add a third server to `web_servers` in `variables.tf` (`red = 8083`) and apply. Only the
new server is created, because `for_each` tracks each server by its name.

### 6. Cause drift

Someone deletes a server by hand:

```sh
docker rm -f tf-lab-web-blue
terraform plan
```

Terraform compares the state with what really exists and plans to create the missing server.
Apply to repair it.

### 7. Test the code

```sh
terraform test
```

[`tests/lab.tftest.hcl`](tests/lab.tftest.hcl) uses mocked providers, so it creates nothing. One
test checks the outputs, and the other that a port below 1024 is refused.

## Check the result

| Command | Expected |
| --- | --- |
| `curl -s localhost:8081 \| grep Served` | `Served by blue` |
| `docker exec tf-lab-db pg_isready -U lab` | `accepting connections` |
| `terraform plan` (with the same `-var` as your last apply) | `No changes.` |
| `terraform test` | `2 passed, 0 failed` |

## Clean up

```sh
terraform destroy
rm -rf .terraform .terraform.lock.hcl terraform.tfstate*
docker ps -a --filter name=tf-lab    # lists nothing
```

Destroy also deletes the database volume. The downloaded images stay; remove them with
`docker image rm nginx:1.29-alpine postgres:17-alpine` if nothing else uses them.

## Try it yourself

1. Create a Docker network by hand, then bring it under Terraform with an `import` block.
2. Protect the database volume with `prevent_destroy`, and see what `terraform destroy` says.
3. Rename `docker_container.db` to `docker_container.database` without replacing the container,
   using a `moved` block.

## Interview questions

1. **What is the state file for, and where should a team keep it?** It maps code to real
   resources. Keep it in a remote backend with locking, encryption and limited access, because
   it holds secrets in plain text.
2. **What did Terraform do when you deleted a container by hand?** It refreshed the state, saw
   the difference (drift) and planned to create the container again.
3. **Why use `for_each` here and not `count`?** `for_each` tracks items by key. With `count`,
   removing one from the middle shifts the numbers and replaces others.
4. **How does Terraform decide the order of creation?** It builds a graph from the references
   between resources, and works on independent ones in parallel. `depends_on` is for a
   dependency that no reference shows.
5. **When would you write a module?** When the same group of resources is needed more than
   once, or needs a clear interface. Mention inputs, outputs and pinned module versions.
