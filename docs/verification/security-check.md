# Security check before going public

- **Date:** 2026-12-26
- **Jira:** JOB-105
- **Checked:** the code of this change, its image, and the running stack on one computer

JobOps is not public yet. The last part of this page is what the public address (JOB-104) has to
add. The checks with a test run on every pull request, in `tests/test_security.py`.

## Result

| Item | Before | Now | Kept by |
| --- | --- | --- | --- |
| Tries at one account | 10 in 15 minutes, for passwords and links; fewer for codes | The same | `test_password_sign_in.py`, `test_second_step.py` |
| Tries from one computer | No limit | 60 sign-in and sign-up forms in 15 minutes | `test_security.py` |
| Wrong agent keys | No limit | 30 a minute from one computer, then every call waits | `test_security.py` |
| Security headers | On pages only | On every answer, also errors, files, `/healthz` and `/mcp` | `test_security.py` |
| Content security policy | Strict, no `unsafe` | The same, now also on errors | `test_security.py` |
| HTTPS only (HSTS) | Missing | Sent when `JOBOPS_APP_URL` is `https://` | `test_security.py` |
| Pages without a session | None open but sign-in and `/healthz` | The same, and a new open page fails a test | `test_security.py` |
| Error pages | No stack traces, but an unknown address named settings and `.env` | A plain page, or JSON for programs | `test_security.py` |
| Wrong input | The answer repeated what was sent | It does not | `test_security.py` |
| Failed queries in the log | With their values, which can be personal | Without | `test_security.py` |
| Secrets in the repository | None in all 208 commits | The same | `secrets` in CI, push protection on GitHub |
| Secrets in the image | None | The same | `check_image_files.py` and Trivy in CI |
| Python packages | None high or critical with a fix | The same, checked on every pull request | `dependencies` in CI |
| App image | 2 critical and 87 high, all without a fix | 0 critical, 53 high, all without a fix | `image` in CI, and a scan every week |
| Rights of our containers | No root user, but the default rights | No rights, and none can be gained | `test_security.py` |

Secrets are only in `.env` on the computer or server, which is in neither git nor the image. The
settings refuse to start on another host name without a sign-in, a long `JOBOPS_MCP_TOKEN`, a
`JOBOPS_SECRET_KEY` and an `https://` address.

## Accepted, and why

- **53 high findings in the Debian packages of the app image.** Debian has no fix for them yet. The
  weekly scan fails as soon as one has. Moving from Debian 12 to 13 removed both critical ones.
- **The database image** (`postgres:17-alpine`): one critical and some high findings in `gosu`, a
  small program that switches the user when the container starts. The critical one is about TLS, and
  `gosu` opens no connections. An older download has more in its Alpine packages; `docker compose
  pull db` gets the current one.
- **The telemetry image** (`grafana/otel-lgtm`): no critical, but 193 high findings, most with a
  fix in newer versions. It must not be reachable from outside, and is not: its ports are on
  `127.0.0.1` only.
- **The limits per computer are in memory.** A restart forgets them. The limits per account are in
  the database.
- **A computer with a wrong agent key blocks a right one next to it** for up to a minute. Telling them
  apart would show a guesser that a guess was right.

## For the public address (JOB-104)

- [ ] `JOBOPS_PROXY_IPS` is the proxy's address. Otherwise all visitors share one limit, and one
      of them can keep the others from signing in. Check it from two networks.
- [ ] The proxy replaces `X-Forwarded-For` from outside, limits slow and very large requests, and
      sends plain HTTP on to HTTPS.
- [ ] From outside, only the proxy's ports answer: not 3000, 4317, 4318, 5433 or 8000.
- [ ] Grafana has a password of its own.
- [ ] `docker compose pull` on the server, then the scan of all three images again.
- [ ] The answer from outside has `Strict-Transport-Security`, and no `Server: uvicorn`.
