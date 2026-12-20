# Hands-on labs

Small labs for the tools that job postings ask for most. Do a lab from start to finish
before adding its tool to a resume.

| Order | Lab | What you build |
| --- | --- | --- |
| 1 | [Terraform](01-terraform/README.md) | Web servers and a database, described as code |
| 2 | [Ansible](02-ansible/README.md) | Two web servers behind a load balancer, set up over SSH |
| 3 | [Jenkins](03-jenkins/README.md) | A pipeline that tests, packages and smoke-tests an app |
| 4 | [Argo CD with Helm](04-argocd-helm/README.md) | Deployments to Kubernetes driven by Git |
| 5 | [Selenium and Postman](05-selenium-postman/README.md) | Browser and API tests for the same app |

Every lab runs on a laptop and costs nothing: no cloud account is used.

## Before the first lab

- **Docker** with Compose v2: Docker Desktop, or on a Mac the free
  [Colima](https://github.com/abiosoft/colima). Give it 4 CPUs and 6 GB of memory
  (lab 4 needs the most).
- **git**, **curl** and **openssl**.
- A bash or zsh terminal. On Windows, use WSL 2.

Each lab lists what else it needs. Run its commands from the lab's own folder.

## How to use a lab

The finished files are in each folder. To learn the tool, read a file, close it, and write
it again yourself in a copy of the folder. Compare when you are done. The **Try it
yourself** tasks have no answer in the repo on purpose.

## Rules

- Passwords and keys are generated on your machine, into files that git ignores. Never
  write one into a guide or commit one.
- Finish with the **Clean up** section, so that the next lab starts with free ports.

## Automatic checks

Each lab has a `check.sh` that runs its main steps, checks the results and cleans up. The
[Labs workflow](../../.github/workflows/labs.yml) runs all five when a lab changes. It does
not cover the steps done in a web page, or the **Try it yourself** tasks.

[`sample-app/`](sample-app/) is the small notes app that labs 3 and 5 use. To add a lab,
copy [`template.md`](template.md).
