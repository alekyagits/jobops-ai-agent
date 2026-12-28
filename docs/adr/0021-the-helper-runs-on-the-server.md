# 0021: The tailor helper runs on the server, in containers of its own

- **Status:** Accepted
- **Date:** 2026-12-28
- **Jira:** JOB-146

## Context

[ADR 0009](0009-a-helper-starts-the-agent.md) put the helper on the person's computer, because
the agent is installed and signed in there. JobOps has moved to a server since, so **Tailor
resume** and the resume chat were the last parts that needed that computer to be on.

The agent's vendor offers a sign-in token for places without a browser. It lasts a year, and it
belongs to one person's subscription.

## Decision

- The same helper runs on the server as two services in `compose.helper.yaml`, one for each of
  the owner's accounts. They start with the server and again after a crash. The file is only used
  where `.env` names it, so `make tailor-helper` still works on a computer.
- They use the published image of the app, so the helper and the database always match. The
  agent's program is not in the image, which is public: a script installs one fixed version on the
  server and checks its checksum.
- The token and the second account's agent key are files in `/etc/jobops-helper`. Only root and a
  system user made for the helper can read them. They are not in `.env`, the image, the web app,
  Git or Terraform.
- The containers run as that user, without privileges, on a read-only disk. The agent keeps only
  the two tailoring tools, and no longer sees JobOps' own settings.
- When the agent is not signed in or has reached its limit, the page says so.

## Consequences

- Tailoring and the chat work with every computer off. Each resume counts towards the limits of
  the owner's subscription, together with their other use.
- The token has to be replaced every year. `helper.sh check` fails in its last 30 days.
- **Only the owner's own accounts may have a helper here.** A subscription is for one person.
  Anyone else needs a helper with their own sign-in.
- The helpers are separate in what they work for, not in what they could reach. Each takes only
  its own account's requests, the database hides the other account's rows from it
  ([ADR 0011](0011-keep-people-apart-in-the-database.md)), and its agent's key opens only that
  account. But both have the database password and can read the files in `/etc/jobops-helper`.
  The agents get neither. That is enough for two accounts of one person.
- Someone with root on the server can read the token. Cancel it in the account's settings if the
  server is lost.
- The helpers use the server's own network, because the database and the app listen only on its
  127.0.0.1. They could reach other local services there; the agent's lack of tools is what
  prevents that.
- A new server needs the program, a token and a key again; nothing of them is in a backup.

## Alternatives considered

- **systemd services on the server itself:** the helper would need its own Python environment,
  which has to be updated together with the image after every merge.
- **The program inside the image:** simpler to start, but the image is public and about 320 MB
  larger for everyone, also where no helper runs.
- **A model API key:** no yearly token, but paid per resume.
- **The helper on the computer, connected to the server:** works, but only while that is on.
