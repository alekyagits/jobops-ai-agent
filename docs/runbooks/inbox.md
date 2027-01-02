# Runbook: Import roles from the board-check inbox

- **Applies to:** `jobops.inbox`, the worker's hourly task `inbox.check`, `make inbox`
- **Last checked:** 2026-12-30 (JOB-155)

A board check outside JobOps writes one JSON file per check to a private GitHub repository, in one
folder per profile: `runs-usa/` for the profile `usa`. JobOps reads the new files and lists their
roles under **From inbox** in that profile. The format is described in `SPEC.md` of that repository.

## Symptoms

- You want to switch the import on.
- Roles of the last check are missing under **From inbox**.
- The log has an error that starts with `ALERT inbox`.

## Switch it on

1. Sign in to GitHub **as the owner of the inbox repository**. Under **Settings > Developer settings >
   Personal access tokens > Fine-grained tokens**, create a token with:
   - **Repository access:** Only select repositories, and only the inbox.
   - **Permissions:** Contents, **Read-only**. Nothing else.
2. Put it in `.env` on the computer where the worker runs, and nowhere else:

   ```sh
   JOBOPS_INBOX_ENABLED=true
   JOBOPS_INBOX_REPO=owner/jobops-inbox
   JOBOPS_INBOX_TOKEN=
   JOBOPS_INBOX_PROFILE=usa
   ```

   The profile is the id of the profile, not the name of the user. For more folders, name them all:
   `usa,india=alekya` puts `runs-usa/` into the profile `usa` and `runs-india/` into `alekya`. A
   file whose own `profile` is not that of its folder is rejected.
3. Start the worker again, so that it has the new settings: `docker compose up -d worker`. It
   imports at its start. To look first, keep `JOBOPS_INBOX_ENABLED=false` for the worker and try it
   as below with `-e JOBOPS_INBOX_ENABLED=true` after `exec`.

The token ends on the day you chose. Put a reminder in your calendar.

## Import by hand

```sh
docker compose exec worker python -m jobops.ingest inbox --dry-run   # counts, stores nothing
docker compose exec worker python -m jobops.ingest inbox
```

Outside the containers it is `make inbox DRY=1` and `make inbox`.

## What an import does

| In the file | In JobOps |
| --- | --- |
| A new role, live or unverified | Listed under **From inbox** until it closes. Its number is the same for everyone and depends only on the India/USA switch; jobs you apply to or skip count but are not shown. Nothing is saved for you |
| A role it knows | Its facts change. Your stage, notes and resumes never do |
| `closed` | The posting closes. An application stays in the tracker |
| `unverified`, for a role it knows | Nothing |

- What the check says about a job shows on the job's page under **Board check**. Only the
  person of the folder sees it.
- Everyone whose profile is named in `JOBOPS_INBOX_PROFILE` sees all the jobs, whatever folder they
  came from. What they save, apply to, skip and write stays their own.
- Every page that shows the job names **Inbox** as its source.
- With a country chosen above the list, only its jobs show. A role whose places name none of the
  countries counts as in the country of its folder.
- A posting that a job board lists too keeps the board's title, places and description.
- A posting stays open while another live role or another opening on a board shares it.
- An import never opens a role's link. Once a day JobOps looks whether it still works
  ([closed-links](closed-links.md)). The job description comes from the file, as plain text of at most
  20,000 characters. A file without one leaves the text we have as it is. While a role that no board
  lists has none, its score and a tailored resume rest on little more than the title.
- Without a `req_id`, a role is known by its link and title. Another title is another role.
- Other sites list the same job under other links. Without a `req_id`, the same company, title and
  places are the same job, listed once. The company's own number and link win.
- A file may have 5 MiB and 500 roles. A larger one is rejected.

## Check

1. See what was imported, with the counts of each file. Every role counts at most once; the rest of
   `received` did not change:

   ```sh
   docker compose exec db psql -U jobops -d jobops -c "SELECT path, result, received, inserted, updated, closed, skipped, problem, at FROM inbox_run ORDER BY id DESC LIMIT 10;"
   ```

2. In Grafana (Explore, Loki, service `jobops-worker`), search for `inbox`. A skipped role is a
   warning with its place in the file and the reason. A rejected file or a failed pull is an error
   with `alert=inbox`.

## Fix

| The log says | Do |
| --- | --- |
| `GitHub answered HTTP 401` | The token is wrong or has ended. Make a new one |
| `HTTP 403` or `404` | The token cannot read this repository, `JOBOPS_INBOX_REPO` is wrong, or there is no folder `runs-` and the profile's id, such as `runs-usa` |
| `there is no profile` | Set `JOBOPS_INBOX_PROFILE` to the id of the profile, or `folder=id` if they differ |
| `was rejected: it is for another profile` | The file is in the wrong folder. Send it again in the right one |
| `was rejected: schema_version` | The format is newer than JobOps. Update JobOps, then import with `--retry` |
| `was rejected:` something else | Nothing of the file was imported. Send the roles again in a new file |
| `run_id was already imported` | Give the new file a `run_id` of its own |
| `was not imported` | The database refused it. The next hour tries again |

A failed pull is tried again every hour. A rejected file is not, unless you use `--retry`. One bad
file, role or folder never stops the others.

To stop at once, set `JOBOPS_INBOX_ENABLED=false` and start the worker again, or delete the token on
GitHub.

## Verify

`python -m jobops.ingest inbox` prints the counts of each new file, and then `nothing new` when you run
it again. The roles are on the jobs page under **From inbox**.

## Related

- [Telemetry](telemetry.md)
- [ADR 0011: keep people apart in the database](../adr/0011-keep-people-apart-in-the-database.md)
