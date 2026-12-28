# Runbook: find out what JobOps did

Grafana is at http://127.0.0.1:3000, under **Explore**. The app reports as service `jobops`,
the scheduler as `jobops-worker`, and the tailor helpers of a server as `jobops-helper-owner` and
`jobops-helper-usa`. Everything stays on this computer.

## Dashboard

**JobOps pipeline health** is Grafana's home page. The top row answers "is it working?": the
last good run, failed runs, source errors, changed job boards, MCP errors and the scoring
backlog. Below are the last runs (click one for its trace), numbers per source, and the
warnings and errors. It shows the last 7 days unless you pick another range.

It is `grafana/dashboards/jobops.json`, loaded when the container starts. Edit the file; Grafana
picks it up within a minute. Counts come from metrics sent once a minute, so they can be off by
a little; the `run` table is exact.

## Alerts

| Alert | When | Runbook |
| --- | --- | --- |
| Source keeps failing | a source had errors in its last 3 runs | [source-failures](source-failures.md) |
| Job board changed its format | an answer of the latest run had an unexpected shape | [source-contract](source-contract.md) |
| Scoring backlog is growing | over 100 more postings wait than at the week's lowest point | [scoring-backlog](scoring-backlog.md) |

They show in the **Alerts** panel of the dashboard and under **Alerting**; each links to its
runbook. Nothing is sent: to get a message, add a contact point in Grafana. The rules are in
`grafana/provisioning/alerts.yaml`; after an edit, run `docker compose restart lgtm`. While the
app is off there is no data, and no alert.

## Traces (Tempo)

| Trace | Spans |
| --- | --- |
| A run | `ingest run`, with one span per source, `store postings`, `prescore` and `eval` |
| A posting | `posting`, with `fetch`, `store` and `prescore`; later `posting updated` and `agent score` |

- All runs: `{ name = "ingest run" }`. One run: `{ span.jobops.run_id = 42 }`.
- One posting: `{ span.jobops.posting_id = 123 }`. The id is in the address of its job card.
- A posting keeps one trace for life: the trace id is the first half of its fingerprint.
  Select a time range that covers the work you look for.
- A posting gets spans when a run adds or changes it, not when a run only sees it again.
- Postings are fetched, stored and pre-scored in batches, so these spans show the times of the
  batch. Each posting span links to the run or request that did the work.
- Postings from before JOB-54 have no `posting` span, so Grafana says the root span is missing.

## Metrics (Prometheus)

| Metric | Labels | What it counts |
| --- | --- | --- |
| `jobops_ingest_fetched_total` | `source`, `region` | postings fetched |
| `jobops_ingest_new_total` | `source`, `region` | postings seen for the first time |
| `jobops_ingest_errors_total` | `source` | companies that failed |
| `jobops_ingest_run_duration_seconds` | `trigger`, `status`, `regions` | how long runs took (histogram) |
| `jobops_ingest_last_success_seconds` | | when a run last succeeded, also in part (Unix time) |
| `jobops_source_contract_failures_total` | `source` | answers that changed shape |
| `jobops_source_failed_runs` | `source` | latest runs in a row with an error |
| `jobops_source_changed_boards` | `source` | companies whose answer changed shape in the latest run |
| `jobops_score_backlog` | `profile` | recent open postings that wait for an agent score |
| `jobops_score_agent_scored` | `profile` | stored postings with an agent score |
| `jobops_llm_results_total` | `kind`, `outcome` | agent results saved or rejected |
| `jobops_mcp_tool_errors_total` | `tool` | MCP tool calls that failed |

New postings per source in the last day: `sum by (source) (increase(jobops_ingest_new_total[1d]))`.
`region` is `india`, `us`, `several` for a posting in both, or `other`, so each posting counts once.
**Jobs in** at the top of the dashboard filters by it. Errors have no region: a board that fails may
serve several countries. `regions` of a run are the countries that were on.
The counters start at zero when the worker starts; `increase` allows for that. The `run` table
has the exact counts of every run.

For a few minutes after a restart the two score gauges show twice, from the old and the new app:
use `max by (profile) (jobops_score_backlog)`.

## Logs (Loki)

Every line is JSON, on stdout and in Loki, with `trace_id` and `span_id` when it belongs to a
trace. Lines written during a run also have `run_id`, and lines about one posting `posting_id`:

```
{service_name="jobops-worker"} | run_id="42"
{service_name=~"jobops.*"} | posting_id="123"
{service_name=~"jobops-helper-.+"} | detected_level="error"
```

A posting has no id until it is stored. Until then its lines have `source` and `external_id`.

Without Grafana: `docker compose logs --no-log-prefix worker | grep '"run_id": 42'`.
