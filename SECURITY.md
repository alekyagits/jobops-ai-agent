# Security policy

JobOps is a personal project. Its owner runs it on a small private server for a few invited
people. It has no public address.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

Open a **confidential issue** on the GitLab project (tick "This issue is confidential" when
creating it). Include:

- what you found and where (file, commit or endpoint)
- steps to reproduce
- the impact you expect

You can expect a first reply within 7 days. Fixes land through the normal pull request
flow into `develop`.

## Supported versions

Only the latest commit on `develop` is supported.

## How the project handles sensitive data

- **Secrets** live only in `.env`, which is git-ignored. `.env.example` lists the keys with
  placeholder values.
- **Personal data** (profiles, resumes, the experience bank and database dumps) is
  git-ignored. Only `profiles/example.yaml`, with fake data, is committed.
- **Secret scanning:** gitleaks runs in the pre-commit hook and in CI.
- **Network exposure:** every service in the compose files binds to `127.0.0.1`. Other devices
  reach the app only through a private network in front of it.
- **Sign-in:** without it the app answers only on its own computer. With it, people sign in with
  Google or a password, and always with a code from an authenticator app
  ([runbook](docs/runbooks/sign-in.md)). Agents need a token or a key for the MCP server.
- **People apart:** everyone sees only their own data, which the database enforces too
  ([ADR 0011](docs/adr/0011-keep-people-apart-in-the-database.md)).
- **Containers:** the app image runs as a non-root user.

The [security check](docs/verification/security-check.md) has the details and the accepted risks.

If you spot a secret or personal data committed by mistake, report it as above, even if it
looks like a placeholder.
