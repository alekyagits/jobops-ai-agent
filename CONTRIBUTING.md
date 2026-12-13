# Contributing

JobOps is a personal project. The code is public so it can be read, but it has **no
license**: nobody else may reuse, copy or redistribute it. Issues and suggestions are
welcome; outside merge requests are unlikely to be accepted.

These notes are mainly the working rules for the project itself.

## Setup

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker and GNU make.

```sh
uv sync                                  # create .venv with the dev tools
git config core.hooksPath .githooks      # enable the repo hooks (once per clone)
cp .env.example .env                     # then fill in real values
make up                                  # start app, Postgres and otel-lgtm
```

## Branches and merge requests

- **GitLab is the primary repo.** GitHub is a read-only mirror of `develop`.
- Branch from `develop` as `feature/JOB-<n>-<short-slug>`, where `JOB-<n>` is the Jira key.
- Open a merge request into `develop`. It needs a green pipeline to merge. The pipeline runs
  ruff, pyright, a gitleaks scan of the full history and the commit-message check, then the
  tests, then builds the Docker image and scans it with Trivy (it fails on HIGH or CRITICAL
  vulnerabilities that already have a fix).
- Never push directly to `develop` or `main`; the pre-push hook blocks it.

## Commits

- Start the subject with the Jira key: `JOB-12: add push mirror`.
- Use the imperative mood, 72 characters or fewer for the subject, and explain the *why*
  in the body.
- **Commits are authored by a person, with no AI attribution.** The commit-msg hook and a
  CI job reject `Co-Authored-By:` trailers naming an AI tool and "Generated with <AI>"
  lines.

## Checks

The pre-commit hook and CI run the same checks. Run them yourself with:

```sh
make lint         # uv.lock matches pyproject.toml, ruff, format check, pyright (strict)
make data-check   # profiles/*.yaml (with the example) and the watchlist validate
make test         # pytest
```

CI adds three gates on top:

- **Lockfile:** `uv lock --check` in the `lint` job. After changing dependencies in
  `pyproject.toml`, run `uv lock` and commit `uv.lock` with it.
- **Data:** the `data` job runs both validators on merge requests that touch
  `profiles/`, `src/jobops/data/`, `profiles.py` or `watchlist.py`, and on every push
  to `develop` and `main`. Neither needs a database.
- **Coverage:** the `test` job fails below `COVERAGE_FLOOR` (line and branch coverage
  combined, set in `.gitlab-ci.yml`), and publishes a Cobertura report, so merge
  request diffs mark covered and uncovered lines. Raise the floor as coverage grows;
  never lower it. Local `make test` has no floor, since tests that need Postgres skip
  without it.

New code needs type hints and tests. Keep secrets and personal data out of commits;
gitleaks will stop most mistakes, but not all.

## Docs

- Architecture decisions: [`docs/adr/`](docs/adr/)
- Runbooks: [`docs/runbooks/`](docs/runbooks/)
- Postmortems: [`docs/postmortems/`](docs/postmortems/)
