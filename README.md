# JobOps

JobOps finds junior-to-mid Software, DevOps/SRE, Automation, AI and database jobs in India and the
United States, scores each one against your profile and says why, tracks your applications, and
tailors your resume to a job. It runs on your own computer or on a small server, for one person or
several.

- **Collects** jobs six times a day from company career sites and two remote job boards (Himalayas
  and We Work Remotely), and from Adzuna if you switch it on.
- **Scores** every job from 0 to 100 by rules, and the best ones again with a language model.
- **Tracks** each application through six stages, with follow-up reminders and a weekly goal. It can
  read company replies from your mailbox and suggest the next stage.
- **Tailors** your resume from facts you confirmed, as an Indian or US PDF, and changes it in a chat.
- **Keeps people apart:** with sign-in on, each person sees only their own data.

No model is built in. Your own agent does the language-model work over MCP, and everything else
works without one.

**Contents:** [Development](#development) · [Running the stack](#running-the-stack) ·
[Profiles](#profiles) · [Pre-score](#pre-score) · [Agent score](#agent-score) ·
[Job list](#job-list) · [Tracker](#tracker) · [Job mailbox](#job-mailbox) ·
[Import roles](#import-roles-from-a-board-check) · [Add a job](#add-a-job-yourself) ·
[Eval set](#eval-set) · [Project docs](#project-docs)

## How it works

```mermaid
flowchart LR
    sources[Career sites and job boards] --> worker[Worker]
    mailbox[Job mailbox] --> worker
    inbox[Board-check inbox] --> worker
    worker --> db[(PostgreSQL)]
    db <--> app[Web app and MCP server]
    browser[Your browser] <--> app
    agent[Your agent] <--> app
    helper[Tailor helper] <--> db
    helper --> agent
```

The worker collects, cleans and pre-scores jobs on a schedule. The web app shows them and serves the
MCP server that an agent uses. The tailor helper starts your agent when you press a button. The app,
the worker and the helper send traces, metrics or logs to Grafana.

It is written in Python 3.12 with FastAPI, HTMX, SQLAlchemy and Procrastinate, on PostgreSQL 17.
Resumes are made with Typst. The reasons behind the main choices are in the
[architecture decisions](docs/adr/).

## Development

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker and GNU make.

```sh
uv sync                                  # create .venv and install dev tools
git config core.hooksPath .githooks      # enable repo hooks (once per clone)
uv run pre-commit run --all-files
make test
```

## Running the stack

```sh
cp .env.example .env     # then set a real POSTGRES_PASSWORD
make up                  # app, Postgres and grafana/otel-lgtm, waits until all are healthy
make logs                # follow logs
make down                # stop (data volumes are kept)
```

| Service | URL |
| --- | --- |
| Worker | no port; runs the schedule (`docker compose logs worker`) |
| App | http://127.0.0.1:8000 (job list; health: `/healthz`, demo trace: `/hello`) |
| MCP server | http://127.0.0.1:8000/mcp (Streamable HTTP, off until you pick an agent) |
| Grafana | http://127.0.0.1:3000 (opens the pipeline health dashboard) |
| Postgres | `127.0.0.1:5433` (change with `POSTGRES_HOST_PORT`) |
| OTLP | gRPC `127.0.0.1:4317`, HTTP `127.0.0.1:4318` |

Secrets live only in `.env`, which is git-ignored.

### On a server

Every merge into `develop` publishes an image for amd64 and arm64 to GitHub Container Registry.
`compose.prod.yaml` runs it on top of `compose.yaml`: nothing is built on the server, services
always restart, logs have a size limit, and ports stay on 127.0.0.1. In the server's `.env`:

```sh
COMPOSE_FILE=compose.yaml:compose.prod.yaml
```

After that, `docker compose pull` and `docker compose up -d --wait` start it. `make smoke-prod`
tests that stack locally, next to a running one. The image never holds `.env`, `profiles/`,
`prompts/` or `resumes/`; CI checks every layer. See
[ADR 0010](docs/adr/0010-one-image-for-both-processors.md).

### Database migrations

`make up` applies migrations automatically: a one-shot `migrate` service runs
`python -m jobops.db upgrade head` before the app starts. Migrations live in
`src/jobops/db/migrations/` so they ship inside the image.

```sh
make migrate                                       # apply from the host (uses .env)
uv run python -m jobops.db current                 # show the applied revision
uv run python -m jobops.db revision -m "add x"     # new migration from model changes
```

### Watchlist

[`src/jobops/data/watchlist.yaml`](src/jobops/data/watchlist.yaml) lists the companies
to collect from, grouped by ATS (Greenhouse, Lever, Ashby, SmartRecruiters, Workable,
Keka, Eightfold, Oracle Recruiting, or a career site with a sitemap). SmartRecruiters companies are
listed but switched off, because its `robots.txt` does not allow reading its API. Each entry has a
`name` and `board_slug`, and can be switched off with `enabled: false`. An entry with
`regions: [us]` is fetched only when that region is on in `JOBOPS_REGIONS`; without `regions` it is
always fetched. `make up` syncs it into the `company` table; after editing, run:

```sh
make watchlist                               # sync now
uv run python -m jobops.watchlist check      # validate the file only
```

Companies removed from the file are switched off, not deleted.

### Discovering new employers through Adzuna

Adzuna finds jobs from employers the watchlist does not know yet. `make discover`
records them and looks for their public Greenhouse, Lever or Ashby board by trying
board slugs guessed from the name. A board that lists one of the employer's Adzuna job
titles becomes a **proposal**; a board that answers but lists none of them is marked
**unconfirmed**, because the slug may belong to another company. Nothing is added to
the watchlist automatically:

```sh
make discover                                         # up to 20 employers per scan
make discover-list                                    # proposals, with the line to paste
uv run python -m jobops.discovery reject "Example Corp"   # hide one for good
```

Paste the lines you accept into `watchlist.yaml` and run `make watchlist`; the next scan
marks them `added`. Employers with no board are tried again after 30 days.

### Run ingestion once

```sh
uv run python -m jobops.ingest               # every source that is switched on
uv run python -m jobops.ingest greenhouse    # one source
```

Greenhouse, Lever, Ashby, Keka, Workable, Eightfold and Oracle Recruiting need no key. Eightfold
and Oracle list jobs without descriptions, so JobOps reads each description once, at most 150 per
company and run. A career site with none of these is read from its **sitemap**, as a search
engine does: JobOps opens the jobs whose title is one of the roles in `src/jobops/data/roles.yaml`,
each once and at most 60 per company and run, and keeps those in the company's `regions`. All but
the first three are undocumented, so every response is checked against a contract; when the shape
changes, that company is skipped with an `ALERT source contract` error and the run carries on
([runbook](docs/runbooks/source-contract.md)). **Adzuna** (keyword search, one search per
profile role and city) is off by default, because every call is metered: the free key
has only 25 test calls in total, and the API Access plan allows 500 a day and 5,000 a
month. To switch it on, set `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` and
`JOBOPS_ADZUNA_ENABLED=true` in `.env`. `JOBOPS_ADZUNA_DAILY_CALLS` and
`JOBOPS_ADZUNA_MONTHLY_CALLS` cap the calls; a run makes only as many searches as the
budget has left, and each run's counts include `calls`. It searches the Indian site, and the
US site too when `us` is on in `JOBOPS_REGIONS`; the countries then take turns, so one cannot
use up the budget. Adzuna's `robots.txt` blocks
crawlers from its API host; we skip that check only for this keyed API, and the key is
masked in stored URLs, logs and errors. Search results are not a full listing, so an
Adzuna listing never counts as missed.

Two **remote job boards** are read without a key. `JOBOPS_REMOTE_BOARDS=false` switches both off.

- **Himalayas**: its public job API, one search per profile role and country that is on. Saved jobs
  are looked up again, 60 in a run, so a job it has closed is closed here too.
- **We Work Remotely**: its public RSS feeds for DevOps and programming, read in full.

Only jobs with one of the roles of `roles.yaml` in the title are kept, and only those open to a
country you search: a job open to the whole world is outside the default area. Both boards ask
for two things, so keep them when you change the pages: name the board as the source, and send
people to the board's own link to apply. Himalayas also forbids passing its jobs on to other job
boards or search engines.

Other job portals have no feed for job seekers, or forbid automatic reading, so JobOps does not
open them: HiringCafe, Wellfound, Y Combinator Jobs, Welcome to the Jungle, ZipRecruiter and
Glassdoor. Add a job from there by pasting its text.

Each run gets a row in `run` (status and counts per source) and every response is kept
in `raw_fetch`. The postings are then normalized and upserted into `posting`, one row
per job (company, normalized title and locations), with one `posting_source` row per
listing. Running it again adds no duplicates; the `new` count says what was new.

Each posting is labelled `new`, `updated` (its content changed), `reposted` (back after
closing, or listed again under a new id) or `closed`. A posting closes when every
source that lists it has answered **2 runs in a row** without it. A company whose fetch
failed is skipped, so a timeout never closes anything. Postings of companies switched
off in the watchlist close at once. Each run's counts include `closed`.

### Scheduler

The `worker` service runs ingestion six times a day (Procrastinate periodic tasks): at **08:00,
13:00 and 19:00 IST**, and at **08:00, 13:00 and 19:00 US Central time**. In India the US runs are
at 19:30, 00:30 and 06:30, and an hour earlier during US daylight saving (March to November).
The times do not depend on the server's clock. `JOBOPS_TIMEZONE` (for example `Europe/London`)
moves the first three to another time zone; the US runs stay. When it starts after a missed
slot (the computer was off), it queues exactly one catch-up run. A running worker also checks the clock every minute, so a slot missed
while the computer slept is caught up soon after it wakes. If the worker was killed during a
run, it marks that run failed at its next start and catches up, with at most 3 runs per
slot. Each run is one trace in Grafana: see [Telemetry](docs/runbooks/telemetry.md).

The worker has three more tasks. The last two are off until you set them up:

| When | Task |
| --- | --- |
| Every day at 03:00 | [Retention](#retention) |
| Every hour, at 10 past | Reads the [job mailbox](#job-mailbox) |
| Every hour, at 45 past (US Central time) | [Imports roles from a board check](#import-roles-from-a-board-check) |

```sh
docker compose logs -f worker      # watch runs
```

### Totals for a public page

JobOps is private, but a portfolio can show how its runs are going. With `JOBOPS_STATS_*` set, the
worker writes one small JSON file to a public bucket after every run: counts and times only, never a
job, a company or anything about a person. It is off until you set it up
([runbook](docs/runbooks/public-totals.md)).

```sh
make stats               # print what would be published; PUBLISH=1 also uploads it
```

### Replay

After a parser fix, re-parse the stored raw responses instead of fetching again.
It only rewrites content; it never closes anything or marks jobs as seen, and running
it twice changes nothing. See [docs/runbooks/replay.md](docs/runbooks/replay.md).

```sh
make replay DRY=1                  # latest run, parse only
make replay RUN=9 SOURCE=lever     # one run, one source
```

### Target area

Only postings with a location in the target area are stored: by default
**Bengaluru, Hyderabad and remote within India**. `JOBOPS_REGIONS` switches whole countries
on, as a JSON list: `["india"]` is the default, and `["india", "us"]` adds the United States. For
other places, set
`JOBOPS_TARGET_LOCATIONS`, a JSON list of location labels such as
`["Bengaluru, India", "Remote, India"]`; it replaces the places of the regions. A posting listed in
several places is kept if any one of them is in the area. Everything else is dropped
before it reaches `posting`; raw responses are still kept, so after widening the area
you can replay recent runs. `run.counts` shows how many postings were outside the area.

After narrowing the area, remove what is already stored outside it (tracked postings
are never deleted):

```sh
uv run python -m jobops.postings.area show              # the regions and area in use
uv run python -m jobops.postings.area purge --dry-run   # what would be deleted
uv run python -m jobops.postings.area purge             # delete now
```

### Regions

`JOBOPS_REGIONS` in `.env` says which countries JobOps searches. After a change, run `make up`.

| Value | Searches |
| --- | --- |
| `["india"]` | India (the default) |
| `["us"]` | the United States |
| `["india", "us"]` | both |

```sh
make regions                  # which are on, and how many jobs each has
make replay REGION=us         # after switching on: its jobs from the latest run, without waiting
make purge REGION=us          # after switching off: count what would be deleted
make purge REGION=us YES=1    # delete it
```

Switching a country off hides its jobs at once and deletes nothing: switch it on again and they are
back. Jobs you saved or applied to stay in the Tracker either way, and a purge never deletes them.
See the [runbook](docs/runbooks/switch-regions.md).

### Skills

Each posting's skills are read from its title and description using the taxonomy in
`src/jobops/data/skills.yaml`: one canonical name per skill (Kubernetes) with the other
ways it is written (k8s, EKS), covering Software, DevOps/SRE, Automation and AI roles.
Experience-bank skills are matched through the same names, so `k8s` in a profile matches
`Kubernetes` in a posting. Add a missing skill or spelling to the YAML, then:

```sh
uv run python -m jobops.postings.skills check       # validate the taxonomy
uv run python -m jobops.postings.skills extract jd.txt
uv run python -m jobops.postings.skills backfill    # re-read skills for stored postings
```

The file also lists tools that only the skill search knows (`scored: false`), such as Amazon S3
and Splunk. They are stored with the others in the table `job_skills`, never change a score, and
are read again whenever a job is saved or its text changes. After editing the file:

```sh
make skills-backfill           # DRY=1 only prints the summary
```

### Retention

Every day at **03:00 IST** the worker deletes postings closed more than 14 days ago
(with their listings) and raw responses fetched more than 14 days ago
(`JOBOPS_RETENTION_DAYS`). Raw responses take most of the database and are only needed to
replay a recent run, so they can go sooner: set `JOBOPS_RAW_RETENTION_DAYS` (for example 7).
Try it with a dry run first; it says how many rows and megabytes would go and how many stay. Open
postings and run history are kept. A posting that any other table points at (saved, applied to,
tracked or with a note) is never deleted;
those tables are found in the database catalog, so new ones are covered automatically.

```sh
uv run python -m jobops.retention --dry-run   # what would be deleted
uv run python -m jobops.retention --dry-run --raw-days 7   # with raw responses kept 7 days
uv run python -m jobops.retention             # delete now
```

Database tests create and drop their own throwaway database, so they need the stack
up (`make up`); without a reachable Postgres they are skipped.

### Browser tests

`make test` checks rules, pages and the database, but no page script runs in it. `make test-browser`
starts the app with a throwaway database and uses it as a person would, with
[Playwright](https://playwright.dev/python/) and a made-up person:

- sign in with a password and an authenticator app, then with a backup code
- search by a skill, and remove it again
- save a job, undo it, mark it as applied and move it to interviewing in the tracker
- ask the chat for a change to a resume, compare it, and apply it (a fixed answer stands in for the AI)
- switch to dark mode, which the next page remembers

An error in the browser's console fails a test too. CI runs them on every pull request and keeps
screenshots and a trace of a failure for 7 days. To watch them:
`uv run pytest -m browser tests/browser --headed --slowmo 300`.

### Backup and restore

```sh
make backup                          # save the database to backups/ (git-ignored)
make backups                         # list them
make restore FILE=<name> TO=new_db   # fill a new or empty database, never an existing one
```

With `JOBOPS_BACKUP_*` set in `.env`, each backup is also uploaded to a private bucket
(Cloudflare R2 or Backblaze B2). The last 14 days are kept in both places
(`JOBOPS_BACKUP_KEEP_DAYS`). When a backup failed, or none worked in the last 24 hours, the admin gets
an email at 07:00, if `JOBOPS_SMTP_*` is set. `.env`, `profiles/`
and `prompts/` are not in a backup. See [docs/runbooks/backup.md](docs/runbooks/backup.md).

## Profiles

A profile holds one job seeker's target roles, experience band, locations, scoring weights
and experience bank, the facts about their work that every resume is built from. There are two ways
to make one: on the web, or in a file.

### On the web

Someone who signs in without a profile sees **Get started**, with three steps:

1. Choose a country, places and ways to work.
2. Upload a resume, Word (.docx) or PDF, up to 5 MB. JobOps keeps only its text
   ([ADR 0015](docs/adr/0015-uploaded-resumes-are-read-in-a-process-of-their-own.md)).
3. Check what JobOps read from it, correct it, and press **Confirm**. That makes the profile and
   scores the stored jobs. Rules read the resume, not a model
   ([ADR 0016](docs/adr/0016-people-can-make-their-profile-on-the-web.md)).

Later, change it under **My details** in the account menu, or upload another resume there. A new
resume adds to the profile and removes nothing that it does not mention. Points that seem to say the
same in other words are shown side by side, and you pick which to keep. Nothing is in use until you
confirm.

### In a file

Real profiles go in `profiles/` and are git-ignored; only
[`profiles/example.yaml`](profiles/example.yaml), with fake data, is committed.

To add one, copy `example.yaml` to `profiles/<id>.yaml` (the file name must match
`profile.id`), edit it, then run `make profiles`. That validates every file first and
lists all problems at once (weights must add up to 100, bank ids must be unique, cities
use the same spelling as postings), then syncs the profiles and their experience-bank
entries to the database. The YAML file is the source of truth: entries removed from the
file are removed from the database. That ends when you confirm your details on the My details
page: they are then kept there, and only `base_resumes` is still read from the file. A location is a
city (`Hyderabad`, `Austin, TX`), a US state, or a country (`India`, `United States`), which means anywhere in it. Its country must be on in
`JOBOPS_REGIONS`. Validate without writing with
`uv run python -m jobops.profiles check`.

### More than one person

Every profile belongs to a user, and with it the scores, notes, resumes, applications and job
emails. Users never see each other's data: the code asks for the person's own rows, and
PostgreSQL's row-level security refuses the rest
([ADR 0011](docs/adr/0011-keep-people-apart-in-the-database.md)). Job postings are shared,
except one that only another user added by hand.

The database starts with one user, `owner`. On your own computer there is no sign-in at first:
everyone who opens the app is the user in `JOBOPS_USER`, and `make profiles` gives the files to
that user. Anywhere else the app starts only with **sign-in**, for the people you invite or accept: with
Google ([ADR 0012](docs/adr/0012-sign-in-with-google.md)), or with a password and an activation
link by email ([ADR 0013](docs/adr/0013-passwords-with-an-activation-link.md)). Both then ask for
a code from an authenticator app ([ADR 0014](docs/adr/0014-a-code-at-every-sign-in.md)). The
[sign-in runbook](docs/runbooks/sign-in.md) has the steps. Others can ask for an account, and an
admin answers on the **Users** page ([ADR 0017](docs/adr/0017-an-admin-decides-who-joins.md)).

```sh
make invite NAME=bela EMAIL=<their address>  # let this address sign up or sign in
make users                                   # who may sign in, and who is signed in
make agent-key NAME=bela                     # a key for their agent, shown once
```

### Resume PDF

Add your contact details, education and certifications under `resume:` in your profile file, as in
`example.yaml`. They are only used for resume PDFs and never sent to a model. Then:

```sh
make resume PROFILE=<id>    # writes resumes/<id>.pdf; needs no containers
```

This puts your whole experience bank on one plain, single-column resume, word for word, so
you can check the details and the look. PDFs are git-ignored. They are made with Typst
([ADR 0006](docs/adr/0006-resume-pdfs-with-typst.md)).

## Pre-score

Every open posting gets a 0-100 score per profile, computed by rules (no AI): role fit,
skills, experience, location and freshness, weighted by the profile's `weights`
(30/30/20/15/5 by default, see
[ADR 0008](docs/adr/0008-keep-the-starting-score-weights.md)). A mismatch lowers
the score; it never hides a posting. Location is compared within the countries the profile names;
a job in any other country gets no points for it. Each dimension's points and the reason for them are
stored in `prescore`, with the skills the posting asks for that the experience bank has and
lacks. Titles map to target roles
through `src/jobops/data/roles.yaml`, which knows Software Engineer, DevOps/SRE, Automation
Engineer, AI Engineer and DBA, and the narrower Platform Engineer, Release Engineer, MLOps, AIOps
and DevSecOps. Any other target role is looked for in titles as written.

Scores are computed after every ingest run and every `make profiles`, only for postings
that are new or changed, or whose score is a day old (freshness moves with time).

```sh
make prescore                     # score what is new or changed (ALL=1: everything)
make top PROFILE=you              # your 20 best postings with their breakdown
```

## Agent score

The best postings also get a score from a language model that reads the whole description.
It rates role fit, skills, experience and location from 0 to 100 and says why; JobOps
turns the ratings into points with the same `weights`, adds freshness from the rules and
stores the result in `agent_score` with the agent and model that gave it. A malformed
result is rejected and nothing is saved. A posting is scored again only when it or your
profile changes. The model is not sent your name, resume path, employers' names or links,
unless you wrote them in a bullet.

Work runs through one interface ([ADR 0005](docs/adr/0005-one-interface-for-llm-work.md)).
The app serves an MCP server at `http://127.0.0.1:8000/mcp`. It works only on this computer
(on another one, set `JOBOPS_APP_URL` and `JOBOPS_ALLOWED_HOSTS`; `.env.example` explains them)
and answers one agent at a time. Give each agent a name (lowercase letters, digits and
dashes) and add the server to it as an HTTP server that sends two headers:
`X-JobOps-Agent: <name>` and `Authorization: Bearer <token>`. Then pick the one you are using:

```sh
make agent NAME=my-agent    # stored in .env as JOBOPS_AGENT; restarts the app
make agent NAME=off         # no agent (the default)
```

The token is `JOBOPS_MCP_TOKEN` in `.env`. `make agent` creates it the first time and does not
print it; copy it from `.env` into your agent's settings. A call with no token or a wrong one
is refused with a 403 and a message that says so. The tailor helper sends the token by
itself. Without a token the check is off, which the app allows only while it answers on this
computer alone. Every other user makes a key of their own under **Agent access** in the account
menu, and sends it in place of the token; their agent reaches only their data.

It has nine tools:

| Tool | What it does |
| --- | --- |
| `get_profile` | target roles, experience, locations and hard filters |
| `get_experience_bank` | roles, projects, bullets and skills |
| `list_unscored_postings` | how to score, and the best postings without a current score |
| `get_posting` | one posting with its description |
| `submit_score` | checks and saves a score |
| `get_tailoring_task` | how to tailor, with one posting and the experience bank |
| `submit_tailored_output` | checks and saves resume content for one posting |
| `get_role_tailoring_task` | a role's instructions, with your base resume, one posting and the bank, in parts |
| `submit_role_tailored_output` | checks and saves a resume tailored for a role |

To score, use the server's `score-jobs` prompt with your profile, or ask your agent to
"score my jobs with jobops". A session takes the best 30 unscored postings; name another
number (1-100) or set `JOBOPS_SCORE_LIMIT`. Each score is saved at once, so a session that
stops halfway loses nothing, and the next one goes on from there.

Your agent sends what it reads to its model provider. Failed tool calls count in the
metric `jobops.mcp.tool_errors`, and the gauge `jobops.score.backlog` shows how many open
postings wait for a score, per profile (counted every 5 minutes).

### Tailored resumes

Use the server's `tailor` prompt with your profile and a job, or ask your agent to "tailor my
resume for job 123 with jobops". The number is in the address of the job's card
(`/jobs/123`), which then links to the PDF. The card also has the agent's notes (what it
stressed, and what the job asks for that your bank does not show) and each line beside the
bank text it came from. Tailoring again replaces the earlier version.

An agent may pick and reword entries of your experience bank for one job, but every line has
to name the entries it came from. JobOps rejects the whole result, and saves nothing, when:

- a line names no entry, or one that is not in your bank;
- a bullet uses work from another role or project;
- a number is not in the entries the line names;
- a skill is not one its entries name.

Employers and dates are not written by the model. The check cannot tell whether a reworded
line still means the same, so read a resume before you send it. Your
name, contact details and education come from your profile file.

The PDF is made when you open it and is not stored. The check runs again each time, so when
your bank no longer supports a line, there is no PDF until you tailor again.

### Resumes tailored for a role

This second way starts from your own resume for a kind of job rather than from the bank
alone. It works for six roles, each with your own instructions for the model: SRE, DevOps,
Developer, Software Engineer, DBA and Automation Engineer.

Put your instructions in `prompts/`, one Markdown file per role: `sre.md`, `devops.md`,
`developer.md`, `software-engineer.md`, `dba.md` and `automation-engineer.md`. The folder is
git-ignored and not in the image, so keep your own backup. The app reads a file each time it
needs it, so an edit counts at once. Another folder can be set with `JOBOPS_PROMPTS_DIR`.

A profile made on the web needs nothing more: its base resume, for every role, is written from the
details you confirmed. For a profile from a file, name your base resume (.docx) for each role you
apply for in that file, and keep it in the same folder:

```yaml
base_resumes:
  devops: asha-devops.docx
  sre: asha-sre.docx
```

`make profiles` reads their text into the database; a missing file stops it with an error.
Then use the server's `tailor-for-role` prompt with your profile, a job and, if you like, the
role. Without one, JobOps guesses it from the job title.

The model gets the role's instructions word for word, your base resume without your name or
contact lines, the posting and your experience bank, and answers with one JSON object
(`resume_output.schema.json`). JobOps then:

- sends back an answer that is not valid JSON for the schema, once, with its problems; a
  second bad answer is not saved and goes to the log;
- puts back your name, contact details, employers, dates, education and certifications, and
  notes each field it put back;
- sends back a resume with a number or skill that is not in your base resume or bank;
- compares the tools the job names with your experience bank and base resume, and has the
  resume filled with the facts that prove the shared ones first. Nothing waits for you, and a
  tool that is only in the job stays off the resume. The page of the job lists all three kinds;
- fits the spacing so the resume fills the 1 or 2 pages you pick beside **Tailor resume**. The
  choice starts at `resume.pages` in your profile (default 2). One that is too long or too short
  is sent back once; if your facts cannot fill the pages, it is saved with a warning.

The India or USA button you are on when you choose **Tailor resume** decides the format, and it
stays with that resume ([ADR 0019](docs/adr/0019-the-country-view-decides-the-resume-format.md)).
Without a button, the job's country counts, and for a job in both countries that of your profile.
A US resume is on Letter paper in its own layout, with Experience first, your city and state only,
a US phone number as (512) 555-0100, American spelling, and no notice period, date of birth or
other personal details. An Indian one is on A4, as your details are written. The page of the job
says which format a resume has.

The PDF has one column and standard headings. The match report, possible knockouts,
questions for you and the change log are on the job's card, never in the PDF.

### The Tailor resume button

Every open job you have not skipped has a **Tailor resume** button, in the list and on its own page.
It makes a resume for a role, as above, without a chat. The page follows it, waiting, working, then a
link to the PDF, and **Resumes** at the top lists every resume with its job id.

The web app cannot start an agent, so a small helper on your computer does
([ADR 0009](docs/adr/0009-a-helper-starts-the-agent.md)). Set it up once:

1. Install your agent's command line and sign in.
2. Put the command in `.env` as `JOBOPS_TAILOR_COMMAND`; `.env.example` explains the format.
   Allow it only the two role-tailoring tools: it reads job descriptions, which anyone can write.
3. Start the helper, and keep its window open while you use the button:

```sh
make tailor-helper
```

It works for the user in `JOBOPS_USER`. Another user makes a key under **Agent access** in the
account menu and starts a helper with `make tailor-helper KEY=1`, which asks for that key.

On a server the helper can run beside the app, so no computer has to be on:
[helper-on-server](docs/runbooks/helper-on-server.md) sets it up
([ADR 0021](docs/adr/0021-the-helper-runs-on-the-server.md)).

It makes one resume at a time. A job whose role has no base resume uses the one of a close role
(Developer and Software Engineer, DevOps and SRE); without that, the button says what is missing.

### Change a tailored resume in a chat

The page of a job with a tailored resume has **Change this resume**. Write what you want, such as
"make the summary shorter", and the same helper has it answered. You see the old and the new
lines, and nothing changes until you choose **Apply**. The chat knows the job, that resume, your
base resume and your experience bank, and each job keeps its own conversation.

It can learn something new too: "I also know Cassandra", or "at Example Corp I moved 12 reports to
Grafana". **Apply** then saves it to your experience bank as well, for every later resume. A
number or skill that neither your data nor your messages have is refused
([ADR 0020](docs/adr/0020-a-chat-changes-a-tailored-resume.md)).

## Job list

http://127.0.0.1:8000 lists a profile's open postings, best first. The score is the agent
score when there is one, else the pre-score, and each job says which. Above it are your numbers, each
one a filter, and up to three **top picks**: the best jobs of the last 3 days with a score of 70 or
more that you have not decided on. They are left out while you filter or search. Filter by role, city,
work mode, lowest score and how long ago it was posted; the filters are in the address, so
a view can be bookmarked. With several countries in
`JOBOPS_REGIONS`, the header has a button for each, **India** and **USA**, next to the logo. A list
has the jobs of one country, never of both: it starts with the country of your profile, and a button
switches it, with its numbers, cities and what you saved or applied to. Remote, hybrid or on-site,
one of a job's locations must be there; a job in both countries is in both lists. Jobs you added by
hand, and decided ones in neither country, are in every list. The Tracker shows all countries.
Only jobs in your countries wait for an agent score. Role matches the job title against one of your target roles, with
the phrases in `roles.yaml`: first the jobs that are that role, then those close to it, marked
Related; cities come from your profile. With several profiles, switch
between them in the account menu, the round button at the top right. My details, Job mailbox, Agent
access, Users (for an admin), dark mode and Sign out are there too.

Search by tool or service in the bar above the list: type, then choose with the mouse or the arrow
keys and Enter. Backspace in the empty bar removes the last skill. The search is in the address too:
`/?skills=Terraform,Kubernetes` lists the jobs that name both. `&match=any` lists those that name at least one, most matches first. It works
together with the filters. `/skills/suggest?q=ter` returns the skills that fit what is typed, with the
number of jobs in the list that have each.

US jobs that say who may take them have a label: US citizens only, US citizens or green card only,
security clearance, no visa sponsorship, or US work authorization needed. The job's page quotes the
sentence. The label is a hint: JobOps can miss an unusual wording, so read the posting. If you need a
visa sponsor, tick it on the My details page, or set `visa_sponsorship_needed: true` in the profile
file: jobs that are closed to you then score lower, but stay in the list.

A job's title opens its card: the score of each part with its reason, the skills you have and
the ones your profile does not show, where it is listed, and the description. With an agent
score it also says why, and what the pre-score was. A click elsewhere on a job opens a short version
beside the list, where you can also write your own **notes**. JobOps never deletes a job with a note.

In the list, the ring around the score fills up with it. The badge beside the title compares the years
a job asks for with those in your profile: green fits you, amber asks for more, grey is not stated.
The clock badge says when the job was posted: filled for today, outlined for the last 3 days.
Skills with a tick are in your profile, those with a dashed outline are not, and the count covers all
of them. **Apply** opens the job on the company's site; it does not mark the job as applied.

Every job has three more buttons, a heart, a tick and a cross in the list:

- **Save** keeps it in the tracker while it is open, and labels it good for the eval set.
- **Skip** hides it from the list and from scoring sessions, and labels it bad. The numbers still
  count it, so they depend only on the country and are the same for every profile.
- **Mark applied** moves it to applied in the tracker, and labels it good. The job leaves the list
  and stays under **Applied**, at every later stage too. It counts like a skipped job, and the list
  says how many are not shown. **Not applied yet** on its page brings it back.

**Show** lists the saved, applied or skipped jobs, whatever their age, and each choice can be
undone. **From inbox** has the jobs of a [board check](#import-roles-from-a-board-check). Undo
also removes the label. After a click in the list, a message with **Undo** stays for a few seconds;
for 10 minutes it can also take back an applied that was the first thing you did.

Postings older than 60 days are left out of the list, in `make top` and in scoring sessions, since
many companies leave old ones open. Nothing is deleted: set `JOBOPS_MAX_POSTING_AGE_DAYS` in
`.env` and run `make up` to change the limit.

The pages are rendered on the server with Jinja2 and HTMX, with no JavaScript build step.
HTMX is kept in `src/jobops/web/static/`, so the page loads nothing from the internet. Without
[sign-in](docs/runbooks/sign-in.md) the app answers only on this computer.

## Tracker

A tracked job is at one of six stages: saved, applied, interviewing, offer, rejected or
withdrawn. `src/jobops/tracker.py` says which moves are allowed and writes a dated event for each
one. **Tracker** at the top lists them, with a tab per stage, and **Board** shows them in a column
per stage. On the board, drag a card to another column, or use
its buttons: they do the same, also on a phone and with the keyboard. While you drag, the columns
the job can go to are outlined. Each card keeps the job's dated history. Undo or Skip on a saved job
removes it from the tracker with its history. A tracked posting is never deleted.

Jobs you applied to or interviewed for without an answer for 14 days come first, as **time to
follow up**. **Followed up** starts the 14 days again and **No reply, close** moves the job to
rejected. An email of the company counts as an answer, unless it only says the application arrived.

Above the jobs you can set a **weekly goal**, from 1 to 99 applications. The bar counts what you
sent since Monday (in `JOBOPS_TIMEZONE`), also when the answer was a rejection. A job moved back to
saved does not count, and one that a company reopens is not counted again.

## Job mailbox

JobOps can also read the replies companies send, from your mailbox, once an hour. It is off
until you set it up ([runbook](docs/runbooks/job-mailbox.md)): with sign-in, each user connects
their own Gmail account on the page **Job mailbox**
([ADR 0022](docs/adr/0022-people-connect-their-own-mailbox.md)); without it, the mailbox is set in
`.env`. JobOps never changes the mailbox, and it stores only the sender, subject, date and message id
of job emails. Newsletters, account notices and job alerts are left out, also those of companies you
applied to (`src/jobops/mail_filter.py`).

It works out which of your applications each email is about (`src/jobops/mail_matching.py`), or which
ones it could be, and what it means (`src/jobops/mail_meaning.py`). The tracker then suggests the next
stage, and nothing changes until you click **Accept**.

## Import roles from a board check

A board check outside JobOps can leave its roles as JSON files in a private GitHub repository. The
worker reads new files every hour and lists the open roles under **From inbox**. The fit and the reason are on the job's page under **Board check**. A file
can carry the text of each job, which is then used for its skills and score, unless a job board
lists the job too. An import never changes a stage, a note or a resume. It is off until you set it
up ([runbook](docs/runbooks/inbox.md)); `make inbox` imports at once, and `make inbox DRY=1` only
counts.

## Jobs that close

A job from a job board closes when the board stops listing it. Jobs from the inbox and jobs you added
are on no board, so every morning at 06:30 JobOps opens their links. If the page says that the job is
closed, it leaves the list. If the page is gone or leads to other jobs, it leaves when the next
check finds the same. A page that cannot be read changes nothing, and some sites are never
opened: click **Job closed?** on such a job. A closed job is
shown nowhere, also not under Saved or Resumes, unless you applied to it: applications keep their
place, notes and resume
([runbook](docs/runbooks/closed-links.md)).

## Add a job yourself

**Add a job** at the top of the list takes a job you found elsewhere. Paste its text, or give
a link and let JobOps fill in the form for you to check. It is then cleaned, pre-scored and
offered for agent scoring like any other job, and marked "Added by you".

- Reading a link works on pages that publish their job details for search engines, as many
  career sites do, and only where robots.txt allows it.
- LinkedIn, Naukri, Indeed, foundit and Instahyre are never opened. Paste the text.
- A job outside `JOBOPS_TARGET_LOCATIONS` is stored too, since you chose it.
- No board is checked for these jobs, so they stay open until they pass the age limit.

## Eval set

To know whether the ranking is any good, label postings for your profile as **good**
(would apply), **maybe** or **bad**. After every ingest run the labelled postings are
ranked with the current rules and weights, and **precision@10** is stored in
`eval_result`: the share of the top 10 you marked good (a maybe counts half). The
history shows whether a rule or weight change helped. Each label keeps a snapshot of the
posting, so the eval set survives postings closing, and labelled postings are never
deleted by retention.

Exports go to `profiles/labels/`, which is git-ignored: labels are personal. The sample
is spread over the ranking (30% top, 40% middle, 30% bottom), so good postings the rules
rank low show up too.

```sh
make eval-export PROFILE=you              # 200 postings to label in a spreadsheet
make eval-import PROFILE=you FILE=profiles/labels/you-2026-12-12.csv
make eval-label PROFILE=you               # or 20 at a time in the terminal (g/m/b/s/q)
make eval PROFILE=you                     # precision@10 now, history, worst misses
```

## Project docs

- [Contributing](CONTRIBUTING.md): branches, commits, checks
- [Security policy](SECURITY.md): how to report a vulnerability
- [Docs](docs/): architecture decisions, runbooks, postmortems, verification records
- [Runbooks](docs/runbooks/README.md): what to do when something does not work
- `make help` lists every command

## License

No license, by decision ([ADR 0002](docs/adr/0002-no-license.md)). The code is public to
read, but all rights are reserved: it may not be copied, modified or redistributed.
