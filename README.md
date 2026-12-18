# JobOps

Job pipeline agent, Phase 1: finds junior-to-mid Software, DevOps/SRE and Automation roles in
Hyderabad, Bangalore and remote India, ranks them per profile with explained scores, tracks
applications and drafts tailored resumes. Runs locally; LLM work happens in an agent session
over MCP.

![The job list: ten fake postings from Example Corp and other made-up companies, ranked by score, with Save, Skip and Applied buttons](docs/images/job-list.png)

*Screenshots show fake data only: made-up companies and the example profile.*

## What it does

- **Collects** jobs three times a day from public job boards (Greenhouse, Lever, Ashby,
  Keka, and Adzuna when switched on) for a watchlist of companies, politely: robots.txt,
  rate limits and a named user agent.
- **Cleans them up:** one posting per job across boards, skills read from the text, and a
  life cycle (new, updated, reposted, closed). Raw responses are kept for replay.
- **Ranks them per profile**, first with explained rules (role, skills, experience,
  location, freshness), then with an AI agent of your choice that reads the description,
  through a local MCP server.
- **Tailors your resume** to one job. Every line must trace back to your experience bank,
  or the result is rejected; the PDF is made with Typst.
- **Or tailors your own base resume** for a role (SRE, DevOps, Developer, Software Engineer,
  DBA, Automation Engineer). Your name, employers, dates and education are put back as they
  were, and every number and skill must come from your resume or bank.
- **Tracks** saved and applied jobs through six stages, and measures ranking quality on
  your own labels (precision@10).
- **Shows its health** in Grafana: one trace per run, metrics, logs and alerts, with
  runbooks for each alert.

![A job card: a score of 90.5 from the agent, the reasons, a breakdown of the five parts, and the skills matched and missing](docs/images/job-card.png)

## Architecture

```mermaid
flowchart LR
    boards["Job boards<br/>Greenhouse, Lever, Ashby,<br/>Keka, Adzuna"]
    agent["Your AI agent<br/>(any MCP client)"]
    you(["You, in the browser"])

    subgraph stack["Docker Compose, on your computer"]
        worker["worker<br/>schedule, ingest,<br/>pre-score, cleanup"]
        app["app<br/>job list, tracker,<br/>MCP server"]
        db[("Postgres<br/>postings, scores,<br/>queue")]
        lgtm["otel-lgtm<br/>Grafana, Tempo,<br/>Loki, Prometheus"]
    end

    boards -- "HTTPS, polite client" --> worker
    worker --> db
    app <--> db
    you -- "127.0.0.1:8000" --> app
    agent -- "/mcp: score, tailor" --> app
    worker -. "traces, metrics, logs" .-> lgtm
    app -. "traces, metrics, logs" .-> lgtm
```

- **worker** runs the schedule with Procrastinate (a Postgres-backed job queue): fetch at
  08:00, 13:00 and 19:00 IST, catch up after missed slots, clean up daily.
- **app** is FastAPI with server-rendered Jinja2 and HTMX pages, and the MCP server the agent
  uses. JobOps calls no model itself: scoring and tailoring happen in your agent's session,
  and every result is checked before it is saved
  ([ADR 0005](docs/adr/0005-one-interface-for-llm-work.md)).
- **Postgres** holds everything, including the job queue. Schema changes are Alembic
  migrations, applied on `make up`.
- **otel-lgtm** receives OpenTelemetry data and serves the Grafana dashboard and alerts
  ([ADR 0003](docs/adr/0003-local-observability-with-otel-lgtm.md)).

Everything binds to 127.0.0.1 and there is no login: it is a personal tool for one computer.
Design decisions are in [`docs/adr/`](docs/adr/).

## Quick start

You need Docker, GNU make, and Python 3.12+ with [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/alekyagits/jobops-ai-agent.git && cd jobops-ai-agent
uv sync                                    # tools for the make targets
cp .env.example .env                       # then set POSTGRES_PASSWORD
make up                                    # build and start; waits until healthy
cp profiles/example.yaml profiles/you.yaml # set profile.id: you, then your roles and bank
make profiles                              # validate and load your profile
```

Open http://127.0.0.1:8000. The first jobs arrive at the next scheduled slot; to fetch now,
run `uv run python -m jobops.ingest`. Grafana is at http://127.0.0.1:3000.

To add agent scores and tailored resumes, connect an MCP client to
`http://127.0.0.1:8000/mcp` and switch it on with `make agent NAME=<name>`
(see [Agent score](#agent-score)).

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
| MCP server | http://127.0.0.1:8000/mcp (Streamable HTTP, no login, off until you pick an agent) |
| Grafana | http://127.0.0.1:3000 (opens the pipeline health dashboard) |
| Postgres | `127.0.0.1:5433` (change with `POSTGRES_HOST_PORT`) |
| OTLP | gRPC `127.0.0.1:4317`, HTTP `127.0.0.1:4318` |

Secrets live only in `.env`, which is git-ignored.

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
Keka). Each entry has a `name` and `board_slug`, and can be switched off with
`enabled: false`. `make up` syncs it into the `company` table; after editing, run:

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

Greenhouse, Lever, Ashby and Keka need no key. Keka's job list is undocumented, so every
response is checked against a contract; when the shape changes, that company is skipped
with an `ALERT source contract` error and the run carries on
([runbook](docs/runbooks/source-contract.md)). **Adzuna** (keyword search, one search per
profile role and city) is off by default, because every call is metered: the free key
has only 25 test calls in total, and the API Access plan allows 500 a day and 5,000 a
month. To switch it on, set `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` and
`JOBOPS_ADZUNA_ENABLED=true` in `.env`. `JOBOPS_ADZUNA_DAILY_CALLS` and
`JOBOPS_ADZUNA_MONTHLY_CALLS` cap the calls; a run makes only as many searches as the
budget has left, and each run's counts include `calls`. Adzuna's `robots.txt` blocks
crawlers from its API host; we skip that check only for this keyed API, and the key is
masked in stored URLs, logs and errors. Search results are not a full listing, so an
Adzuna listing never counts as missed.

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

The `worker` service runs ingestion at **08:00, 13:00 and 19:00 IST** (Procrastinate
periodic task). When it starts after a missed slot (the laptop was off), it queues
exactly one catch-up run. If the worker was killed during a run, it marks that run failed
at its next start and catches up, with at most 3 runs per slot. Each run is one trace in Grafana: see
[Telemetry](docs/runbooks/telemetry.md).

```sh
docker compose logs -f worker      # watch runs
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
**Bengaluru, Hyderabad and remote within India** (`JOBOPS_TARGET_LOCATIONS`, a JSON list
of location labels such as `["Bengaluru, India", "Remote, India"]`). A posting listed in
several places is kept if any one of them is in the area. Everything else is dropped
before it reaches `posting`; raw responses are still kept, so after widening the area
you can replay recent runs. `run.counts` shows how many postings were outside the area.

After narrowing the area, remove what is already stored outside it (tracked postings
are never deleted):

```sh
uv run python -m jobops.postings.area show              # the area in use
uv run python -m jobops.postings.area purge --dry-run   # what would be deleted
uv run python -m jobops.postings.area purge             # delete now
```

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

### Retention

Every day at **03:00 IST** the worker deletes postings closed more than 14 days ago
(with their listings) and raw responses fetched more than 14 days ago
(`JOBOPS_RETENTION_DAYS`). Open postings and run history are kept. A posting that any
other table points at (saved, applied to or tracked, from M4/M5 on) is never deleted;
those tables are found in the database catalog, so new ones are covered automatically.

```sh
uv run python -m jobops.retention --dry-run   # what would be deleted
uv run python -m jobops.retention             # delete now
```

Database tests create and drop their own throwaway database, so they need the stack
up (`make up`); without a reachable Postgres they are skipped.

## Profiles

A profile holds one job seeker's target roles, experience band, locations, scoring weights
and experience bank. Real profiles go in `profiles/` and are git-ignored; only
[`profiles/example.yaml`](profiles/example.yaml), with fake data, is committed.

To add one, copy `example.yaml` to `profiles/<id>.yaml` (the file name must match
`profile.id`), edit it, then run `make profiles`. That validates every file first and
lists all problems at once (weights must add up to 100, bank ids must be unique, cities
use the same spelling as postings), then syncs the profiles and their experience-bank
entries to the database. The YAML file is the source of truth: entries removed from the
file are removed from the database. Validate without writing with
`uv run python -m jobops.profiles check`.

### Resume PDF

Add your contact details and education under `resume:` in your profile file, as in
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
(30/30/20/15/5 to start). A mismatch lowers the score; it never hides a posting. Each
dimension's points and the reason for them are stored in `prescore`, with the skills the
posting asks for that the experience bank has and lacks. Titles map to target roles
through `src/jobops/data/roles.yaml`.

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
and answers one agent at a time. Give each agent a name (lowercase letters, digits and
dashes) and add the server to it as an HTTP server that sends the header
`X-JobOps-Agent: <name>`. Then pick the one you are using:

```sh
make agent NAME=my-agent    # stored in .env as JOBOPS_AGENT; restarts the app
make agent NAME=off         # no agent (the default)
```

It has seven tools:

| Tool | What it does |
| --- | --- |
| `get_profile` | target roles, experience, locations and hard filters |
| `get_experience_bank` | roles, projects, bullets and skills |
| `list_unscored_postings` | how to score, and the best postings without a current score |
| `get_posting` | one posting with its description |
| `submit_score` | checks and saves a score |
| `get_tailoring_task` | how to tailor, with one posting and the experience bank |
| `submit_tailored_output` | checks and saves resume content for one posting |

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

## Job list

http://127.0.0.1:8000 lists a profile's open postings, best first. The score is the agent
score when there is one, else the pre-score, and each job says which. Filter by role, city,
work mode, lowest score and how long ago it was posted; the filters are in the address, so
a view can be bookmarked. Role matches the job title against one of your target roles, with
the phrases in `roles.yaml`; cities come from your profile. With several profiles, switch
between them at the top.

A job's title opens its card: the score of each part with its reason, the skills you have and
the ones your profile does not show, where it is listed, and the description. With an agent
score it also says why, and what the pre-score was.

Every job has three buttons:

- **Save** keeps it in the tracker, also after it closes, and labels it good for the eval set.
- **Skip** hides it from the list and from scoring sessions, and labels it bad.
- **Applied** moves it to applied in the tracker, and labels it good.

**Show** lists the saved, applied or skipped jobs, whatever their age, and each choice can be
undone. Undo also removes the label.

A tracked job is at one of six stages: saved, applied, interviewing, offer, rejected or
withdrawn. `jobops/tracker.py` says which moves are allowed and writes a dated event for each
one. **Tracker** at the top shows how many jobs are at each stage, moves them along and keeps
each job's dated history. Undo or Skip on a saved job removes it from the tracker with its history. A tracked
posting is never deleted.

Postings older than 60 days are left out here, in `make top` and in scoring sessions, since
many companies leave old ones open. Nothing is deleted: set `JOBOPS_MAX_POSTING_AGE_DAYS` in
`.env` and run `make up` to change the limit.

The pages are rendered on the server with Jinja2 and HTMX, with no JavaScript build step.
HTMX is kept in `src/jobops/web/static/`, so the page loads nothing from the internet. There
is no login: the app answers only on this computer.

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

## Development

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker and GNU make.

```sh
uv sync                                  # create .venv and install dev tools
git config core.hooksPath .githooks      # enable repo hooks (once per clone)
uv run pre-commit run --all-files
make test
```

## Project docs

- [Contributing](CONTRIBUTING.md): branches, commits, checks
- [Security policy](SECURITY.md): how to report a vulnerability
- [Docs](docs/): architecture decisions, runbooks, postmortems

## License

No license, by decision ([ADR 0002](docs/adr/0002-no-license.md)). The code is public to
read, but all rights are reserved: it may not be copied, modified or redistributed.
