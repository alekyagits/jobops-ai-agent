# Runbook: Back up and restore the database

- **Applies to:** Postgres (the `db` service), `make backup`, `make backups`, `make restore`
- **Last checked:** 2027-01-02 (JOB-169)

## Symptoms

- An email says that the backup failed, or that there was none in the last 24 hours.
- The disk or the server is lost, or the `pgdata` volume was deleted.
- JobOps moves to another computer.
- `make backup` or `make restore` fails.

## What a backup holds

Everything in the database: jobs, scores, resumes, applications, notes, senders and
subjects from the job mailbox, profiles as they were last synced, and stored job board answers. It does **not** hold `.env`, `profiles/`, `prompts/`
or `resumes/`: copy those yourself.

A backup holds personal data. `backups/` is git-ignored; keep the bucket private.

`make backup` writes `backups/jobops-<date>-<time>.dump`, checks that it can be read and
uploads it if a bucket is set. Only then does it delete old copies: it keeps the last 14 days
that have a backup (`JOBOPS_BACKUP_KEEP_DAYS`), here and in the bucket.

## Check

```sh
make backups     # every backup, and whether it is here, in the bucket or both
```

| Message | Cause | Fix |
| --- | --- | --- |
| `docker is not installed`, `service "db" is not running` | The stack is off | `make up` |
| `not uploaded: no bucket is set` | No `JOBOPS_BACKUP_*` values in `.env` | See "Set up the bucket" |
| `backups to a bucket also need ...` | Only some of the four values are set | Fill in the ones it names |
| `403 SignatureDoesNotMatch` or `403 InvalidAccessKeyId` | Wrong key or region | Copy both keys again; check `JOBOPS_BACKUP_REGION` |
| `403 AccessDenied` | The key may not use this bucket | Give it read and write access to this bucket |
| `404 NoSuchBucket` | Wrong bucket name or endpoint | Compare with the storage's page |
| `database ... is not empty` | The target already has tables | Nothing was changed. Use `TO=another_name` |

### The email about a failed backup

`make backup` notes its result in the database. Every day at 07:00 (`JOBOPS_TIMEZONE`) the worker emails
the admin when the last backup failed, or when none worked in the last 24 hours, such as when cron did
not start it. It comes every day until a backup works. It needs `JOBOPS_SMTP_*`
([sign-in](sign-in.md)) and an admin with an address. A database that was never backed up gives no
email. Neither does a server, worker or database that is down.

The reason is in the email and here, with the newest first:

```sh
docker compose exec db psql -U jobops -d jobops -c "SELECT at, problem FROM backup_run ORDER BY at DESC LIMIT 5;"
```

When nothing was noted for last night, look at the end of `backups/backup.log` and at `crontab -l`.

After a failed upload the new backup is still in `backups/`, and nothing was deleted.

## Fix

### Set up the bucket

1. In Cloudflare R2 or Backblaze B2, create a **private** bucket, and a key that can read and
   write that bucket only.
2. Put these in `.env`, never in the repository or a chat:

   ```sh
   JOBOPS_BACKUP_ENDPOINT=https://<account id>.r2.cloudflarestorage.com
   JOBOPS_BACKUP_BUCKET=jobops-backups
   JOBOPS_BACKUP_KEY_ID=...
   JOBOPS_BACKUP_SECRET_KEY=...
   # Backblaze B2 only: the endpoint is https://s3.<region>.backblazeb2.com
   # JOBOPS_BACKUP_REGION=us-west-004
   ```

3. Run `make backup`, then `make backups`: the new one says `here, bucket`.

### Back up every night on a server

Add a line to `crontab -e`. The time is on the server's own clock, often UTC: 20:30 UTC is
02:00 in India, before the cleanup at 03:00.

```sh
30 20 * * * cd /path/to/jobops && make backup >> backups/backup.log 2>&1
```

### Test a backup without touching your data

```sh
make restore FILE=jobops-2026-12-23-020000.dump TO=jobops_check
docker compose exec db dropdb -U jobops jobops_check
```

### Restore after a loss

1. Put `.env` back, then start only the database: `docker compose up -d --wait db`. Do not run
   `make up` yet: it creates the tables, and restore needs an empty database.
2. Find the newest backup with `make backups`.
3. `make restore FILE=<name>`. A backup that is only in the bucket is downloaded first. Read
   the warning and type the database name. Restoring is all or nothing.
4. `make up`. This also applies migrations that are newer than the backup.

Restore only files you made yourself: a dump can run commands in the database.

## Verify

`make restore` prints the number of jobs, scores, resumes, applications and runs. They match
what `make backup` printed for that file, and the job list opens at http://127.0.0.1:8000.

## Related

- [Retention](retention.md): stored job board answers are most of a backup's size.
- [Local stack](local-stack.md)
- Code: `src/jobops/backup.py`, `src/jobops/bucket.py`.
