# 0007: Run CI on GitHub Actions and merge there

- **Status:** Accepted
- **Date:** 2026-12-18
- **Jira:** JOB-69

## Context

The repo was primary on GitLab, with GitHub as a push mirror. Every merge request ran the
GitLab pipeline on shared runners, which use a monthly allowance of compute minutes. In
December 2026 the allowance ran out, and merge requests could no longer be checked.

GitHub Actions is free for public repositories, and the code is already public on both.

## Decision

Pull requests are opened and merged on GitHub, where `.github/workflows/ci.yml` runs the same
checks as the GitLab pipeline. After a merge, the branch is copied to GitLab with
`git push origin github/develop:develop`. GitLab runs its pipeline only when started by hand.

Since JOB-70 the copy is automatic: the Copy to GitLab workflow pushes `develop` and `main` after
every merge, with a deploy key that can write to the GitLab project only. It never
force-pushes.

The pre-push hook still blocks direct pushes to `develop` and `main`, except a push of the
commit that GitHub already has on that branch.

## Consequences

- Checks run on every pull request again, at no cost.
- Two CI files describe the same checks and must be kept in step.
- GitLab keeps `develop` and `main` in step, but its merge requests are no longer used.
- The deploy key is a credential: it lives only as a GitHub secret, and rotating it means
  replacing both halves (GitLab deploy key and GitHub secret).
- GitLab still copies its protected branches to GitHub. After a copy the two are the same,
  so that copy changes nothing.

## Alternatives considered

- **A self-hosted runner on a free cloud VM:** the free VM still pays for its IPv4 address,
  needs a card on file, and has 1 GB of memory, so pipelines would be slow.
- **A runner on the laptop:** free, but pipelines wait whenever the laptop is off.
- **Buying more GitLab minutes:** a recurring cost for a personal project.
