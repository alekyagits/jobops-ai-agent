# Security policy

JobOps is a personal project that runs locally on one laptop. It is not hosted, and there
is no production deployment.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

Open a **confidential issue** on the GitLab project (tick "This issue is confidential" when
creating it). Include:

- what you found and where (file, commit or endpoint)
- steps to reproduce
- the impact you expect

You can expect a first reply within 7 days. Fixes land through the normal merge request
flow into `develop`.

## Supported versions

Only the latest commit on `develop` is supported.

## How the project handles sensitive data

- **Secrets** live only in `.env`, which is git-ignored. `.env.example` lists the keys with
  placeholder values.
- **Personal data** (profiles, resumes, the experience bank and database dumps) is
  git-ignored. Only `profiles/example.yaml`, with fake data, is committed.
- **Secret scanning:** gitleaks runs in the pre-commit hook and in CI.
- **Network exposure:** every service in `compose.yaml` binds to `127.0.0.1`, and the MCP
  server listens on localhost only.
- **Containers:** the app image runs as a non-root user.

If you spot a secret or personal data committed by mistake, report it as above, even if it
looks like a placeholder.
