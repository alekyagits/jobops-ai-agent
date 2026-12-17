# Runbook: A source keeps failing

- **Applies to:** `jobops.sources`, every source
- **Last checked:** 2026-12-17

## Symptoms

- The alert **Source keeps failing**: the source had at least one error in each of its last 3
  runs (about a day).
- The runs are `partial`, or `failed` when no source worked.

The company's postings stay as they were: none are closed, but new ones are missed. Other
companies and sources are not affected.

## Check

1. See which companies fail and why. In Grafana (Explore, Loki):

   ```
   {service_name="jobops-worker"} |= "source" |= "failed for"
   ```

2. Try the source by hand. It prints every error:

   ```sh
   uv run python -m jobops.ingest greenhouse
   ```

## Fix

| What you see | Cause | Fix |
| --- | --- | --- |
| Every source fails | No internet connection | Fix the connection; the next run catches up |
| One company, HTTP 404 | It moved to another job board, or closed this one | Find its new board (`README.md`, watchlist), or set it to `enabled: false` |
| HTTP 403, a login or a bot check | The site refuses us | Do not work around it: set the company to `enabled: false` |
| HTTP 429 | Too many requests | Lower the source's rate; see [ADR 0004](../adr/0004-polite-http-client-for-sources.md) |
| HTTP 5xx or timeouts | The site has problems | Wait a day; nothing is lost |
| `contract failure` | The answer changed shape | [Source contract runbook](source-contract.md) |

After a change to the watchlist, run `make watchlist`.

## Verify

`uv run python -m jobops.ingest <source>` ends with 0 errors. The alert clears within a few
minutes.

## Related

- [Find out what JobOps did](telemetry.md)
