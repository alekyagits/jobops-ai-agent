# Runbook: Old data is not cleaned up

- **Applies to:** `jobops.retention`, the daily cleanup
- **Last checked:** 2026-12-17 (JOB-68)

## Symptoms

- The database keeps growing. Stored job board answers (`raw_fetch`) take most of the space:
  about 80 to 470 MB a day, depending on how many runs there were.
- Answers or closed postings older than `JOBOPS_RETENTION_DAYS` (14 by default) are still
  there.

## What the cleanup does

It deletes closed postings and stored answers older than the retention period. It never
deletes open postings, runs, or a posting that you saved, applied to or tailored a resume
for. After it, replay cannot go back further than the retention period.

The worker runs it at 03:00 IST. A computer that is off at 03:00 skips it, so a starting
worker also queues one when none has finished in the last 24 hours. A laptop that is off at
night is cleaned up the next time Docker Desktop starts. A worker that stays up for days
without a 03:00 run (the computer asleep with Docker running) is not, until it restarts.

## Check

1. How old the oldest stored answer is, and how big the database is:

   ```sh
   docker compose exec db psql -U jobops -d jobops -c "SELECT min(fetched_at), count(*), pg_size_pretty(pg_database_size('jobops')) FROM raw_fetch;"
   ```

2. Whether the cleanup ran, and when:

   ```sh
   docker compose exec db psql -U jobops -d jobops -c "SELECT id, status, scheduled_at FROM procrastinate_jobs WHERE task_name LIKE 'retention.%' ORDER BY id DESC LIMIT 5;"
   ```

   No rows means it has never run. At start the worker logs `no cleanup in the last 24 hours:
   queued one` when it queues one.

## Fix

Usually a restart is enough: `docker compose restart worker`. Check first that no run is going
(see [catch-up](catch-up.md)). Or run it by hand:

1. See what it would delete:

   ```sh
   uv run python -m jobops.retention --dry-run
   ```

   It prints, for example: `would delete 0 closed postings and 0 raw responses older than
   2026-12-03 05:04 UTC; kept 0 tracked`.

2. Delete for real:

   ```sh
   uv run python -m jobops.retention
   ```

Postgres reuses the freed space for new rows; the files on disk do not shrink. That is
enough while the cleanup keeps up.

## Verify

The same dry run prints `would delete 0 ...`, and the oldest stored answer is younger than
the retention period.

## Related

- [Replay](replay.md): only works within the retention period.
- Code: `src/jobops/retention.py`. Retention: R10, JOB-34.
