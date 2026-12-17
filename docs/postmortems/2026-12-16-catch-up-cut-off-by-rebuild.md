# Postmortem: A rebuild cut off a catch-up run

- **Date of incident:** 2026-12-16
- **Duration:** 47 minutes (06:44 to 07:31 IST)
- **Severity:** low
- **Jira:** JOB-65

Blameless: describe systems and decisions, not people.

## Summary

The 19:00 IST run of 15 December was missed while the computer was off. When Docker Desktop
started the next morning, the worker began a catch-up run. A rebuild one minute later
recreated the worker and stopped the run halfway. The run stayed `running` for good, and the
worker took that as proof the slot was covered, so it would not catch up again. No data was
lost; new postings arrived 47 minutes late.

## Timeline

All times IST, 16 December 2026, unless noted.

- 15 Dec, 19:00: slot missed, Docker Desktop off. Expected: catch-up exists for this.
- 06:42: Docker Desktop started, to roll out a merged change. The worker starts and queues one
  catch-up run.
- 06:43: run 21 (catch-up) starts and stores 58 answers.
- 06:44: the rebuild recreates the worker container. Run 21 stops before any posting is
  stored; its row stays `running` and its queue job `doing`.
- 06:45: detected: the open-job count had not changed, and run 21 still said `running`.
- 06:49: JOB-65 opened.
- 06:54: run 21 and its queue job marked failed, using the fix before it was merged. No
  posting changed.
- 07:00: fix merged.
- 07:28: rebuild, after checking that no run was going. The new worker queues a catch-up.
- 07:31: resolved: run 22 fetches all four sources with no errors and adds 20 postings.

## Root cause

- Why did the run stop? The rebuild recreated the worker container while it was fetching.
- Why did that block catch-up? A killed process cannot record how its run ended. The run kept
  status `running` and its queue job `doing`, and the worker counted both as the slot being
  covered. Nothing ever cleared them.
- Why did the rebuild happen during a run? Nothing checked for one. And starting Docker
  Desktop and rebuilding straight away is the moment when catch-up is most likely to run.

## What went well / what didn't

- Went well:
  - Answers are stored before they are parsed, and postings only at the end of a run, so the
    cut-off run left nothing half-written.
  - The `run` table showed the stuck run at once.
  - The fix was written and tested before the stuck rows were touched, and then used to
    clear them.
- Didn't:
  - No check for a running fetch before rebuilding.
  - No dashboard or alert yet: it was noticed because a count looked wrong.
  - The fix was checked against the database, but not by stopping a worker during a real
    run.

## Action items

| Action | Jira | Status |
| --- | --- | --- |
| On start, mark runs whose process is gone as failed; catch up once; at most 3 runs a slot | JOB-65 | Done |
| Check that no run is going before a rebuild ([catch-up runbook](../runbooks/catch-up.md)) | | Done |
| Show failed runs and the last good run on a dashboard | JOB-55 | Done |
| Try the recovery by stopping the worker during a real run | | Open |
| Make `make up` wait while a run is going | | Open |
