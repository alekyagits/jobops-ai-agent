# Runbook: A scheduled run was missed

- **Applies to:** `jobops.worker`, catch-up runs
- **Last checked:** 2027-01-02

## Symptoms

- No run for a slot in the `run` table, or on the dashboard under **Last runs**. The slots are
  08:00, 13:00 and 19:00 IST, and the same times in US Central time: 19:30, 00:30 and 06:30 IST,
  or an hour earlier during US daylight saving.
- **Last good run** on the dashboard is more than 7 hours ago.

Runs only happen while Docker Desktop and the worker are up. A computer that is off at a slot
misses it; that is expected, and catch-up is how it is made good.

## How catch-up works

When the worker starts, it first marks runs failed whose process is gone (a worker killed
mid-run cannot record how its run ended). Then it looks at the most recent slot. If no
scheduled or catch-up run since then is going or got anything done, it queues one catch-up
run. Several missed slots still give one run. A slot that already had 3 failed runs is not
caught up again, so a run that keeps crashing does not hit the job boards over and over.
Manual runs do not count for a slot.

A running worker makes the same check every minute by the real clock. This is for a computer
that slept: the scheduler's own timer stops during sleep, so after waking it is hours late.
Expect the catch-up run within about a minute of waking. If a slot passes while that timer is
still late, the run starts 10 minutes after the slot. After an attempt, the check waits 10
minutes before the next one.

## Check

1. See what the worker decided:

   ```sh
   docker compose logs worker | grep -E "catch-up|catching up|interrupted|missed runs"
   ```

   | Line | Meaning |
   | --- | --- |
   | `missed the 19:00 IST run: queued one catch-up run` | Catch-up is queued or running |
   | `run 21 was interrupted: marked failed` | A run was cut off; catch-up follows if needed |
   | `missed the 13:00 CST run: ...` | The same, for a slot in US Central time (`CDT` in summer) |
   | `3 runs failed since ...: not catching up` | Runs keep failing: see the worker logs and [source failures](source-failures.md) |
   | `catch-up is off (JOBOPS_CATCH_UP=false)` | Turned off in `.env` |
   | `the check for missed runs failed` | Usually the database was not ready; it tries again in a minute |
   | Nothing | The slot was covered, or it is less than 10 minutes late and the scheduler runs it itself |

2. See the latest runs:

   ```sh
   docker compose exec db psql -U jobops -d jobops -c "SELECT id, trigger, status, started_at, finished_at FROM run ORDER BY id DESC LIMIT 5;"
   ```

## Fix

| Cause | Fix |
| --- | --- |
| The worker is not running | Start Docker Desktop, then `make up`; catch-up runs on start |
| Catch-up is off | Remove `JOBOPS_CATCH_UP=false` from `.env`, then `make up` |
| 3 runs failed for the slot | Fix the cause first; then fetch once by hand: `uv run python -m jobops.ingest` |

Before `make up` or `docker compose restart worker`, check that no run is going. Recreating
the worker stops a run halfway (see the
[postmortem](../postmortems/2026-12-16-catch-up-cut-off-by-rebuild.md)):

```sh
docker compose exec db psql -U jobops -d jobops -c "SELECT id, trigger, started_at FROM run WHERE status = 'running';"
```

No rows: safe. A row: wait for it to finish, usually within 10 minutes. Avoid the minutes
just after a slot (see [Symptoms](#symptoms)), and just after Docker Desktop starts, when catch-up
may begin. The same goes for the first minutes after the computer wakes.

## Verify

A new run with trigger `catch_up` or `scheduled` and status `succeeded` or `partial`, and
**Last good run** on the dashboard back to minutes.

## Related

- [Postmortem: catch-up cut off by a rebuild](../postmortems/2026-12-16-catch-up-cut-off-by-rebuild.md)
- Code: `src/jobops/worker.py`. Catch-up: R1.2. Recovery of killed runs: JOB-65. Checks after sleep: JOB-77.
