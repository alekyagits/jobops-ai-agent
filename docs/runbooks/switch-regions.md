# Runbook: Switch a country on or off

- **Applies to:** `JOBOPS_REGIONS`, `jobops.regions`, `jobops.replay`, `jobops.postings.area`
- **Last checked:** 2026-12-26 (JOB-114)

## Symptoms

- You want jobs from another country, or no longer want them.
- A user sees "JobOps does not search for jobs in United States at the moment".
- A country is on, but its jobs do not show yet.

## Check

```sh
make regions
```

It says for each country whether it is on, and how many open postings are stored.

## Switch a country on

1. Add it in `.env`, then restart outside the hours of a run (08:00, 13:00, 19:00):

   ```sh
   JOBOPS_REGIONS=["india", "us"]
   ```

   ```sh
   make up
   ```

2. Show its jobs without waiting for the next run:

   ```sh
   make replay REGION=us DRY=1   # count only
   make replay REGION=us
   ```

The replay reads the answers of the latest run again and contacts no job board. Boards that belong
to one country only (`regions` in the watchlist) and Adzuna were not asked while the country was
off, so their jobs come with the next run.

## Switch a country off

Take it out of `JOBOPS_REGIONS` and run `make up`. From then on:

- its jobs are in nobody's list and wait for no agent score. A job that is also in a country that
  is on stays;
- what people saved, applied to or added by hand stays visible;
- the stored jobs stay as they are. Runs neither update nor close them, so after months off some
  are out of date. The first two runs after switching on close what is gone;
- `make profiles` refuses a profile file that names a place there.

## Delete its jobs

Only when the country is off, and only if you want the space back or a clean start:

```sh
make backup
make purge REGION=us          # counts, deletes nothing
make purge REGION=us YES=1    # deletes
```

Postings that anybody saved, applied to or has a resume for are never deleted, and neither are
jobs added by hand. There is no undo except the backup; a job that is still open comes back with a
run once the country is on.

## Verify

`make regions` shows the new numbers. In the job list, someone who looks for work in both countries
has a **Region** filter only while both are on.

## Related

- [Replay](replay.md), [Retention](retention.md), [Backup](backup.md)
