# Contributing

JobOps is a personal project. The code is public so it can be read, but it has **no
license**: nobody else may reuse, copy or redistribute it. Issues and suggestions are
welcome; outside pull requests are unlikely to be accepted.

These notes are mainly the working rules for the project itself.

## Setup

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker and GNU make.

```sh
uv sync                                  # create .venv with the dev tools
git config core.hooksPath .githooks      # enable the repo hooks (once per clone)
cp .env.example .env                     # then fill in real values
make up                                  # start app, Postgres and otel-lgtm
```

## Branches and pull requests

- **Work is merged on GitHub** (`alekyagits/jobops-ai-agent`) and then copied to GitLab, which
  keeps the same branches. See [ADR 0007](docs/adr/0007-ci-on-github-actions.md).
- Branch from `develop` as `feature/JOB-<n>-<short-slug>`, where `JOB-<n>` is the Jira key.
- Push it to GitHub and open a pull request into `develop`. It needs green checks to merge.
  GitHub Actions runs ruff, pyright, a gitleaks scan of the full history and the
  commit-message check, then the tests, then builds the Docker image, runs it and scans it
  with Trivy (it fails on HIGH or CRITICAL vulnerabilities that already have a fix).
- After a merge, the **Copy to GitLab** workflow pushes `develop` or `main` to GitLab within a
  few minutes. No pipeline starts there. To copy by hand (if the workflow failed):

  ```sh
  git remote add github https://github.com/alekyagits/jobops-ai-agent.git   # once
  git fetch github
  git push origin github/develop:develop
  ```

- Never push directly to `develop` or `main`. The pre-push hook blocks it, except the copy
  above: a commit that GitHub already has on that branch.

### Copy to GitLab: one-time setup

The workflow pushes with an SSH deploy key that can write to the GitLab project only.

1. Make a key pair: `ssh-keygen -t ed25519 -N "" -C copy-to-gitlab -f gitlab-deploy-key`.
2. GitLab, **Settings > Repository > Deploy keys > Add new key**: paste
   `gitlab-deploy-key.pub`, tick **Grant write permissions to this key**.
3. GitLab, **Settings > Repository > Protected branches**: for `develop` and `main`, add the
   deploy key to **Allowed to push and merge**.
4. GitHub, **Settings > Secrets and variables > Actions > New repository secret**: name
   `GITLAB_DEPLOY_KEY`, value the whole private key file `gitlab-deploy-key`.
5. Delete both files.

### GitLab is behind or ahead

The workflow never force-pushes. If it fails because GitLab has a commit GitHub does not
(someone merged on GitLab), bring that commit to GitHub through a pull request, then run the
workflow again from **Actions > Copy to GitLab > Run workflow**.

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
make test-browser # the app in a real browser (Playwright)
```

CI adds five gates on top:

- **Lockfile:** `uv lock --check` in the `lint` job. After changing dependencies in
  `pyproject.toml`, run `uv lock` and commit `uv.lock` with it.
- **Data:** the `data` job runs both validators on pull requests that touch
  `profiles/`, `src/jobops/data/`, `profiles.py` or `watchlist.py`, and on every
  pull request into `main`. Neither needs a database.
- **Coverage:** the `test` job fails below `COVERAGE_FLOOR` (line and branch coverage
  combined, set in `.github/workflows/ci.yml`), and keeps the coverage and test reports
  for 7 days. Raise the floor as coverage grows;
  never lower it. Local `make test` has no floor, since tests that need Postgres skip
  without it.
- **Browser:** the `browser` job signs in, searches, tracks and chats in a real browser. Give a
  new page script a test there; keep everything else in the faster `make test`.

- **Docs:** the `docs` job fails when a pull request changes the app and no `.md` file; see
  [Docs](#docs).

New code needs type hints and tests. Keep secrets and personal data out of commits;
gitleaks will stop most mistakes, but not all.

## Docs

Docs are part of a change, and a change is done only when every `.md` file is still true. Search them
for what you changed (names, settings, commands, numbers), and update in the same pull request:

| What changed | Update |
| --- | --- |
| A feature, page, button, setting or command | `README.md`, and `.env.example` for a setting |
| A job source | `README.md` and the [source contract](docs/runbooks/source-contract.md) runbook |
| How to run, fix or recover something | its runbook, and the [index](docs/runbooks/README.md) |
| A decision that is hard to reverse | a new decision record; an old one is replaced, not rewritten |
| Checks, branches or the way of working | this file |
| Where it runs, who can reach it, how secrets are kept | [`SECURITY.md`](SECURITY.md) |

If nothing needs an update, say why on a line of a commit message:
`Docs: none, the page looks the same`. `tests/test_docs.py` also fails when the docs name a command,
module or file that does not exist, or leave out a setting or a job source.

- Architecture decisions: [`docs/adr/`](docs/adr/)
- Runbooks: [`docs/runbooks/`](docs/runbooks/)
- Postmortems: [`docs/postmortems/`](docs/postmortems/)
