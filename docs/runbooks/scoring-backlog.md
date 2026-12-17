# Runbook: The scoring backlog is growing

- **Applies to:** agent scoring through the MCP server
- **Last checked:** 2026-12-17

## Symptoms

- The alert **Scoring backlog is growing**: over 100 more postings wait for an agent score than
  at the lowest point of the last 7 days.

Nothing is broken by this. Postings without an agent score keep their pre-score, so they are
still in the job list; only the ranking is rougher.

## Check

1. On the dashboard, look at **Scoring backlog** and **Postings with an agent score**.

| What you see | Cause |
| --- | --- |
| The scored line is flat | No agent has scored for a while |
| The backlog jumped in one step | New companies in the watchlist, or the profile or the experience bank changed, which makes earlier scores out of date |
| **MCP errors per tool** shows `submit_score` | An agent tries, but its scores are rejected |

2. Check which agent may connect: `JOBOPS_AGENT` in `.env`. `off` turns scoring off.

## Fix

1. Score the best postings: run the `score-jobs` prompt in your agent. The best pre-scores come
   first, so a few batches cover the postings that matter; the backlog need not reach zero.
2. If no agent can connect, run `make agent NAME=<agent>` and start a new agent session.
3. If scores are rejected, the reason is in the logs:
   `{service_name="jobops"} |= "submit_score"`.

## Verify

`jobops_score_backlog` goes down within 5 minutes. The alert clears when the backlog is less than
100 above the lowest point of the week. If you do not score, it also clears by itself once the
week has passed and the backlog has stopped growing.

## Related

- [Find out what JobOps did](telemetry.md)
