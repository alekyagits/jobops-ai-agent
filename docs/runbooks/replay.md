# Runbook: Re-parse stored responses after a parser fix

- **Applies to:** `jobops.replay`, `raw_fetch`, `posting`
- **Last checked:** 2026-12-17

## Symptoms

- A parser read something wrong: a wrong experience range, a city not matched, a work
  mode missed, a description cleaned badly.
- An adapter crashed on one company in a run (the run's errors say
  `unexpected ...`), so its postings never reached `posting`.
- A source changed its response shape, the adapter was fixed, and the postings from the
  runs before the fix are missing or wrong.

- A country was just switched on in `JOBOPS_REGIONS`, and its jobs should show before the next run.
  Go to [Switch a country on](switch-regions.md).

## Check

1. Find the run. The latest one is used by default:

   ```sh
   docker compose exec db psql -U jobops -d jobops -c "SELECT id, trigger, status, started_at FROM run ORDER BY id DESC LIMIT 5;"
   ```

2. Fix the parser, add a test for the case, and make sure the suite passes (`make test`).
3. Try the fixed code on the stored responses without writing anything:

   ```sh
   make replay DRY=1                 # latest run
   make replay RUN=9 DRY=1           # a given run
   make replay RUN=9 SOURCE=lever DRY=1
   ```

   It prints, per source, how many responses and postings it read, and lists every
   response it could not read. An unreadable line points at what still needs fixing.

## Fix

1. Replay for real:

   ```sh
   make replay                       # or: uv run python -m jobops.replay --run 9
   ```

   New and changed postings are pre-scored at the same time, so they show in the list at once.

2. Read the summary: `stored N postings: X new, Y changed`. `changed` counts postings
   whose stored content (description, work mode, experience range, locations) changed.
   Those postings are now labelled `updated`.

## Verify

- Run the same replay again: it must say `0 new, 0 changed`. Replay is idempotent.
- Spot-check a posting you expected to change, for example:

  ```sh
  docker compose exec db psql -U jobops -d jobops -c "SELECT title, experience_min, experience_max, work_mode, status FROM posting WHERE title ILIKE '%devops%' LIMIT 5;"
  ```

## What replay does not do

- It contacts no job board. Only the stored responses are read.
- It does not count misses, close postings, reopen closed ones, or change seen times.
  An old run says nothing about what is live now; real runs handle that.
- It cannot go further back than `JOBOPS_RETENTION_DAYS` (14 by default): older raw
  responses are deleted by the daily cleanup ([retention](retention.md)). Replaying such a run says
  `its raw responses are past retention`.
- Replaying a run that is not the latest works, with a warning: content from that run
  can replace newer content only where the merge rules prefer it (a longer description,
  a known work mode or experience range).

## Related

- Raw storage: R2.2 (JOB-18). Dedupe and merge rules: JOB-32. Lifecycle: JOB-33.
  Retention: JOB-34. Replay: JOB-35.
- Code: `src/jobops/replay.py`, `src/jobops/postings/dedupe.py`.
