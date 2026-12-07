# 0003: Local observability with OpenTelemetry and grafana/otel-lgtm

- **Status:** Accepted
- **Date:** 2026-12-07
- **Jira:** JOB-9, JOB-10

## Context

Phase 1 runs on one laptop, but should be observable the same way a hosted service is:
traces, metrics and logs, with a path to a hosted backend later.

## Decision

- The app uses the OpenTelemetry SDK and exports traces, metrics and logs over OTLP/HTTP.
- Locally, the single-container `grafana/otel-lgtm` image (Grafana, Loki, Tempo,
  Prometheus and an OTel collector) receives them, pinned to a fixed version.
- Logs also go to stdout as JSON with `trace_id` and `span_id`.
- Health-check requests are excluded from traces.

## Consequences

- One `make up` gives a full observability stack with no accounts or keys.
- Moving to Grafana Cloud later only changes the OTLP endpoint settings.
- otel-lgtm is for development only; it is not a production setup.

## Alternatives considered

- **Separate Grafana, Loki, Tempo and Prometheus containers:** more config for no gain at
  this stage.
- **Plain text logs:** harder to search and to link to traces.
