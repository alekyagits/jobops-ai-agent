# 0004: One polite HTTP client shared by all job sources

- **Status:** Accepted
- **Date:** 2026-12-08
- **Jira:** JOB-17

## Context

M1 collects postings from several public job-board endpoints three times a day. Each
source must be treated politely (R2.4), and one failing source must not fail the run
(R2.3). If every adapter made its own HTTP calls, these rules would drift between sources.

## Decision

- Adapters never create HTTP clients. They receive one shared `PoliteClient` per run.
- The client sends an identifying User-Agent (`JOBOPS_USER_AGENT`) on every request.
- Each source has its own rate limit: the adapter's default, overridable with
  `JOBOPS_SOURCE_RATE_LIMITS`.
- robots.txt is fetched once per site and cached. Errors follow RFC 9309: a 4xx means
  no rules; a 5xx or an unreachable site means disallow everything.
- Network errors, timeouts, 429 and 5xx are retried with exponential backoff and jitter
  (tenacity), honouring `Retry-After` up to 120 s. Other 4xx are not retried.
- Every final response, success or error, goes to an `on_response` hook so the raw body
  can be stored before parsing (JOB-18).
- Sources run concurrently; inside a source, companies are fetched one by one. Errors are
  caught per company and per source and recorded in the run's counts.
- Each adapter lists its exact endpoints in its docstring under `Endpoints:`; a test
  enforces it.

## Consequences

- Politeness, retries and raw storage behave the same for every source; a new adapter
  only describes URLs and parsing.
- A run is `failed` only when every source fails; otherwise it is `partial` or `succeeded`.
- Retries make a slow source slower, bounded by `JOBOPS_HTTP_MAX_ATTEMPTS` and the
  backoff cap.

## Alternatives considered

- **Per-adapter clients:** simpler at first, but rules drift and raw storage gets missed.
- **A global rate limit:** too slow for some sources and too fast for others.
