# Runbook: A closed job is still in the list, or an open one is gone

- **Applies to:** `jobops.links`, the daily look at the links of jobs that no board checks
- **Last checked:** 2027-01-02 (JOB-166)

## Symptoms

- A job from the inbox, or one you added, leads to "no longer accepting applications", to a page
  that is not found or to a list of other jobs, and it is still in the list.
- A job that is still open has left the list and says **Closed**.

## What the check does

Jobs from a job board close when the board stops listing them. Jobs from the inbox and jobs added by
hand are on no board, so the worker opens their links every day at 06:30 (`JOBOPS_TIMEZONE`), before
the morning run. It also does so when it starts and when the inbox brought new jobs, but opens a link
at most once in 12 hours.

| The page | What happens |
| --- | --- |
| Says the job is closed, expired or filled | The job closes at once |
| Is not found, or leads to another page of the same site | It closes if the next check finds the same |
| Shows the job | Nothing. A job that the check closed in the last 14 days comes back |
| Is blocked, slow, down, or needs a sign-in or JavaScript | Nothing. It is tried again the next day |

If all jobs of one site look closed (5 or more), the site has probably changed: they also have to
look closed twice.

LinkedIn, Naukri, Indeed, Foundit and Instahyre are never opened, and robots.txt is followed on every
other site. For those, use **Job closed?** in the list or **Job closed** on the job's page. That
counts for everyone who shares the job, and **Put it back** undoes it. What a person says counts more
than the page, which is not opened any more.

A closed job is shown nowhere: not in a list, the tracker, Resumes or the numbers. Only a job you
applied to stays under **Applied** and in the tracker, with its stage, notes and resume. If the job
opens again, it is back where it was, also as a saved job. Like any closed
job, one that nobody tracks is deleted after `JOBOPS_RETENTION_DAYS`.

## Check

1. What the check found for a job (its number is in the address of its page):

   ```sh
   docker compose exec db psql -U jobops -d jobops -c "SELECT * FROM link_check WHERE posting_id = 123;"
   ```

   `reason` says what it saw, `gone` how often in a row the page was gone, `person` what someone
   answered instead.

2. What it would do now with every link that is due, without changing anything:

   ```sh
   docker compose exec worker python -m jobops.links --dry-run
   ```

## Fix

- **Still in the list:** click **Job closed?**. If its page clearly says so and the check missed it,
  add the wording to `_CLOSED` in `src/jobops/links.py`, with a test.
- **Wrongly closed:** open the address of the job's page (`/jobs/` and its number) and click
  **It is open: put it back**.
- **Switch it off:** set `JOBOPS_LINK_CHECK=false` in `.env` and run `docker compose up -d`. The
  buttons still work.

## Verify

The worker's log has a line that starts with `links:` with the number of pages for each result.
