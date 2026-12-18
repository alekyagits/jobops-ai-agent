# Phase 1 Definition of Done: end-to-end check (JOB-59)

**Date:** 2026-12-18, on the laptop, the stack as `make up` runs it (develop at `ae86237`,
migration 0015).

**Definition of done:** ingest, pre-score, agent scoring, web UI, tracker and tailored resume
output all run locally.

**Result:** met. Every step ran on the real stack on one day, with the real profile and the
fake `example` profile. Each row says what was done and what showed it worked.

| Step | What was done | Evidence | Result |
| --- | --- | --- | --- |
| Ingest | Scheduled runs on their own: the morning catch-up, 08:00 and 13:00 | `run` 26, 27 and 28 succeeded; see below | Pass |
| Pre-score | Rules scored every open posting for each profile; `make profiles` re-scored the stale ones | 1325 pre-scores per profile; "pre-scored 7 postings (1128 unchanged)" | Pass |
| Agent scoring | An agent session read three postings and scored them through the MCP server | `submit_score` saved totals 75.0, 56.5 and 31.5; the job card shows "Agent" | Pass |
| Web UI | Job list, a role filter, a job card, the tracker and a resume PDF | All 200, the PDF as `application/pdf`; `/healthz` 200 | Pass |
| Tracker | On the fake profile: save, undo, save, applied, then interviewing and withdrawn on the tracker | State followed each click; a click marked cross-site got 403 | Pass |
| Tailored resume | `get_tailoring_task` then `submit_tailored_output` on the fake profile | "10 lines from 8 bank entries", PDF of 1 page with employer and dates from the bank | Pass |
| Role tailoring (JOB-71) | `get_role_tailoring_task` on the real profile | A clear error: no base resume for `devops` yet, and how to add one; an unknown role names the six known roles | Pass (waits for base resumes) |
| Observability | Grafana dashboards, alert rules and traces | Dashboards "JobOps" and "JobOps pipeline health"; 3 alert rules inactive and healthy; one `ingest run` trace per run | Pass |

## Ingest runs

| Run | Trigger | Started (IST) | Took | Result |
| --- | --- | --- | --- | --- |
| 26 | catch-up | 06:26 | 3 min 6 s | succeeded |
| 27 | scheduled | 08:00 | 2 min 1 s | succeeded |
| 28 | scheduled | 13:06 | 1 min 47 s | succeeded |

Postings after run 27: 1325 in all, 1135 open. Run 28 added 11 new postings. No source reported an error in any run.

## Found on the way

| Finding | What it means | Action |
| --- | --- | --- |
| Docker Desktop had closed, so the stack was down this morning | Nothing was lost: the 08:00 run had finished, and a missed run is caught up when the worker starts | None |
| The real profile has no `resume:` section | Tailored PDFs leave out email, phone and education | The person adds them to their profile and runs `make profiles` |
| No base resumes yet | Role tailoring cannot start for any role | The person adds `base_resumes:` with their .docx files |
| The `example` profile in the live database predates its `resume:` section | `make profiles` syncs real profiles only, so this copy is old; it is fake data | None needed |

## How to repeat this

1. `make up`, then check that no run has status `running`.
2. Open http://127.0.0.1:8000, a job card and the tracker.
3. In the agent session: the `score-jobs` prompt with a small number, then the `tailor`
   prompt for one job.
4. In Grafana (http://127.0.0.1:3000): the pipeline health dashboard and the latest
   `ingest run` trace.
