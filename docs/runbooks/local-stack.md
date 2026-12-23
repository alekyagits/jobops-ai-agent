# Runbook: Local stack does not start or is unreachable

- **Applies to:** `make up` (app, Postgres, otel-lgtm)
- **Last checked:** 2026-12-07

## Symptoms

- The browser says "This site can't be reached" for http://127.0.0.1:8000 or :3000.
- `make up` fails, or a service never becomes healthy.

## Check

```sh
make ps                      # empty list = stack not running
docker info                  # error = Docker Desktop not running
docker compose logs --tail=50 <service>
```

## Fix

| Symptom | Cause | Fix |
| --- | --- | --- |
| `make ps` shows nothing | Stack not started | `make up` |
| "Cannot connect to the Docker daemon" | Docker Desktop stopped | Start Docker Desktop and wait for "Engine running", then `make up` |
| `ports are not available ... bind` | Another program uses the port (often a local Postgres on 5432) | Change the host port in `.env` (for example `POSTGRES_HOST_PORT=5434`), then `make up` |
| `set POSTGRES_PASSWORD in .env` | `.env` missing or incomplete | `cp .env.example .env` and set a real password |
| `make` is not recognized | Terminal opened before make was installed | Open a new terminal |
| app unhealthy | App crashed on start | `docker compose logs app`; fix and `make up` |
| No new runs in the `run` table | Worker stopped or crashing | `docker compose logs worker`; fix and `make up`. See [catch-up](catch-up.md) |
| Database keeps growing | Cleanup not running (computer off at 03:00) | See [retention](retention.md) |
| `service "migrate" didn't complete successfully` | A migration failed | `docker compose logs migrate`; fix the migration and `make up` |
| `make smoke` or CI `image-smoke` fails at `migrate` with a missing file | A data file or migration is not packaged into the wheel | Check `pyproject.toml` includes it, then `make smoke` |
| `models and migrations differ` from `make migrations-check` or the CI `migrations` job | A model changed without a migration | `uv run python -m jobops.db revision -m "<what changed>"`, review the file, then `make migrations-check` |

## Before `make up`

`make up` recreates the worker, which stops a run that is going. Check first:

```sh
docker compose exec db psql -U jobops -d jobops -c "SELECT id, trigger, started_at FROM run WHERE status = 'running';"
```

No rows: go ahead. See [catch-up](catch-up.md).

## Before changing the Dockerfile or packaging

`make smoke` builds the image and runs it the way `make up` does, in its own network and
containers (it does not touch the stack or its data): migrate and watchlist sync must
succeed, the app must report healthy and answer `/healthz` with 200, and the worker must
still be running after 20 s with no Traceback in its logs. CI runs the same script,
`scripts/ci/smoke.sh`, in the `image-smoke` job. It needs `sh` (Git Bash on Windows).

The smoke network has no route to the internet, catch-up is off
(`JOBOPS_CATCH_UP=false`) and every watchlist company is disabled before the worker
starts, so no job board is contacted. On failure it names the step and prints the logs
of every container; `SMOKE_KEEP=1` leaves the containers for a closer look.

`make smoke-prod` starts the whole production stack (`compose.prod.yaml`) under its own project
name, with no open ports and no internet, and waits until every service is healthy. It first
checks that no private file is in any layer of the image. Run it when a compose file changes.

| Message | Meaning |
| --- | --- |
| `...: not in git` | A file under `src/jobops` is packaged but not committed. Commit it, or move it out of `src/` |
| `...: looks private` | A dump, resume, profile, prompt or `.env` was copied into the image. Fix `.dockerignore` or the `Dockerfile` before pushing |
| worker `unhealthy: last heartbeat ...` | The worker hangs or lost the database: `docker compose logs worker` |

## Before changing a migration

`make migrations-check` upgrades to head, checks that the models match the migrations,
downgrades to base and upgrades again. CI runs the same steps in the `migrations` job.
It works on the database in `.env`, so on the local stack it empties and rebuilds every
table: run `make backup` first (see [backup](backup.md)).

## Before pushing

CI minutes are limited, so CI runs only on merge requests, and its slow jobs only when the
files they check have changed. Pushing a branch runs nothing. Run `make lint` and
`make test` first (with the stack up, or the database tests are skipped).

A source change alone does not build the image in CI. Run `make smoke` when a change adds
files the installed package needs. To run every job, start a pipeline by hand in GitLab.

## Verify

`make ps` shows app, db and lgtm as `(healthy)` and worker as running (`migrate` has exited with code 0), http://127.0.0.1:8000/healthz returns
`{"status": "ok", ...}`, and Grafana opens at http://127.0.0.1:3000.
