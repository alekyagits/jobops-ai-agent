# Runbook: Totals of the runs for a public page

- **Applies to:** `jobops.public_stats`, the worker, `make stats`
- **Last checked:** not yet on a real bucket (JOB-153)

JobOps is private, so a public page cannot ask it anything. The worker writes one file,
`jobops-stats.json`, to a public bucket when it starts and after every scheduled or catch-up run.
The page reads that file. The times of the runs in it are all in `JOBOPS_TIMEZONE`, also those of the
US Central runs, which count in the last 30 days from 9 January 2027 on.

Everyone can read it. It holds counts and times: the latest run, how many sources work, how good
the ranking is, and how the runs of the last 30 days went. It never holds a job, a company, an
application or anything about a person.

## Symptoms

- You want to switch it on or off.
- The page shows old numbers, or none.
- The log says `the public totals were not published`.

## Switch it on

1. In Cloudflare R2, create a **new** bucket, for example `jobops-public`. Never use the backup
   bucket: JobOps refuses to start with it.
2. In the settings of the new bucket, allow public access with its `r2.dev` address.
3. Create an API token with **Object Read & Write** for this bucket only.
4. Put these in `.env` on the computer where the worker runs, and nowhere else:

   ```sh
   JOBOPS_STATS_ENDPOINT=https://<account id>.r2.cloudflarestorage.com
   JOBOPS_STATS_BUCKET=jobops-public
   JOBOPS_STATS_KEY_ID=
   JOBOPS_STATS_SECRET_KEY=
   ```

5. Start the worker again: `docker compose up -d worker`. It publishes at its start.
6. Give the page the public address: `https://<name>.r2.dev/jobops-stats.json`.

## Check

```sh
docker compose exec worker python -m jobops.public_stats     # prints it, publishes nothing
docker compose logs worker | grep "public totals"
```

Outside the containers the first one is `make stats`.

| Message | Cause | Fix |
| --- | --- | --- |
| No message at all | It is off | Set the four `JOBOPS_STATS_*` values |
| `publishing the totals also needs ...` | Only some values are set | Fill in the ones it names |
| `JOBOPS_STATS_BUCKET is the backup bucket` | Backups would be public | Create a bucket of its own |
| `403 AccessDenied` | The token may not write to this bucket | Create one for this bucket |
| `404 NoSuchBucket` | Wrong name or endpoint | Compare with the page of the storage |

## Fix

- After a failed upload the page keeps the older numbers and the next run tries again. To do it now:
  `docker compose exec worker python -m jobops.public_stats --publish`.
- To switch it off, empty the four values, start the worker again and delete the file in the bucket.

## Verify

Open the public address: `published_at` is the time of the last run, in UTC. The file may be five
minutes behind, because it is cached.
