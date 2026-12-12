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
| No new runs in the `run` table | Worker stopped or crashing | `docker compose logs worker`; fix and `make up` (a missed slot is caught up on start) |
| Database keeps growing past ~4 GB | Retention not running (worker down at 03:00 for days) | `uv run python -m jobops.retention --dry-run`, then without `--dry-run` |
| `service "migrate" didn't complete successfully` | A migration failed | `docker compose logs migrate`; fix the migration and `make up` |
| `models and migrations differ` from `make migrations-check` or the CI `migrations` job | A model changed without a migration | `uv run python -m jobops.db revision -m "<what changed>"`, review the file, then `make migrations-check` |

## Before changing a migration

`make migrations-check` upgrades to head, checks that the models match the migrations,
downgrades to base and upgrades again. CI runs the same steps in the `migrations` job.
It works on the database in `.env`, so on the local stack it empties and rebuilds every
table: dump anything you want to keep first.

## Verify

`make ps` shows app, db and lgtm as `(healthy)` and worker as running (`migrate` has exited with code 0), http://127.0.0.1:8000/healthz returns
`{"status": "ok", ...}`, and Grafana opens at http://127.0.0.1:3000.
