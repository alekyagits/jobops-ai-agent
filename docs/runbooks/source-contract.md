# Runbook: A source changed its response shape

- **Applies to:** `jobops.sources`, today the Keka, Workable, Eightfold, Oracle, Sitemap, Himalayas
  and We Work Remotely adapters (`sources/keka.py`, `workable.py`, `eightfold.py`, `oracle.py`,
  `sitemap.py`, `remote_boards.py`)
- **Last checked:** 2027-01-01

## Symptoms

- The alert **Job board changed its format**. It stays until the source has a run without this
  error.
- An error log line starting `ALERT source contract`, with `alert=source_contract`,
  `source` and `company` fields. In Grafana (Explore, Loki, service `jobops-worker`),
  search for `ALERT source contract`.
- The metric `jobops.source.contract_failures` goes up.
- The run is `partial` and counts an error for the source. Other companies and sources
  are not affected, and none of the company's postings are closed.

There is no push notification: the alert shows on the dashboard and in Grafana under Alerting.

## Check

1. The message names the fields that broke, for example `publishedOn: Field required (x12)`.
   One company failing points at that company; all of them failing at a change in the source.
2. Look at what was stored (responses are saved before parsing):

   ```sh
   docker compose exec db psql -U jobops -d jobops -c "SELECT id, run_id, url, status_code, left(body, 300) FROM raw_fetch WHERE source = 'keka' ORDER BY id DESC LIMIT 5;"
   ```

## Fix

1. Update the adapter's contract model and the saved sample (`tests/fixtures/keka/`, fake
   data in the new shape), then run `make test`.
2. Re-parse the stored responses: see [replay](replay.md). Eightfold and Oracle are not replayed,
   nor is We Work Remotely; their next run reads everything again. Nor is Sitemap, and it skips job pages it has already
   read. To make it read them again (also after a change of `JOBOPS_TARGET_LOCATIONS`), delete
   their stored answers: `DELETE FROM raw_fetch WHERE source = 'sitemap';`
3. If the source now refuses us (403, a login or a bot check), do not work around it:
   set its companies to `enabled: false` in the watchlist, or `JOBOPS_REMOTE_BOARDS=false` for
   Himalayas and We Work Remotely.

## Verify

`uv run python -m jobops.ingest keka` ends with 0 errors. The alert clears within a few minutes.

## Related

- [ADR 0004: polite HTTP client](../adr/0004-polite-http-client-for-sources.md)
