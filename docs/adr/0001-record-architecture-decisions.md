# 0001: Record architecture decisions

- **Status:** Accepted
- **Date:** 2026-12-07
- **Jira:** JOB-15

## Context

Decisions about the stack, the data model and the workflow are made across many sessions,
some with AI tools in the loop. Without a written record, the reasons get lost and old
questions get reopened.

## Decision

Significant decisions are recorded as ADRs in `docs/adr/`, numbered in order, using
[`template.md`](template.md). An accepted ADR is not rewritten; a later ADR supersedes it.

## Consequences

- The reasons behind the design stay findable next to the code.
- Writing an ADR adds a small step to big changes.
