# 0002: Publish the code without a license

- **Status:** Accepted
- **Date:** 2026-12-07
- **Jira:** JOB-15

## Context

The repo is public on GitLab and mirrored to GitHub so the work can be seen. It is a
personal project, not a library meant for reuse.

## Decision

The repo has no `LICENSE` file. Under default copyright, the code is visible but nobody
else may legally copy, modify or redistribute it.

## Consequences

- Anyone can read the code; nobody else can reuse it without permission.
- Outside contributions are effectively closed, which `CONTRIBUTING.md` says up front.
- Adding a license later is possible and would be recorded in a new ADR.

## Alternatives considered

- **MIT or Apache-2.0:** would allow reuse, which is not wanted for this project.
