# 0010: Publish one image for amd64 and arm64

- **Status:** Accepted
- **Date:** 2026-12-23
- **Jira:** JOB-93

## Context

JobOps moves from a laptop (amd64) to a small server. The free server it is planned for has an
ARM processor (arm64). Building on the server is slow, needs the source there, and gives an
image that no check has seen.

## Decision

After every merge into `develop`, GitHub Actions builds the image on a real amd64 and a real
arm64 runner, tests each one there, and publishes both under one name in GitHub Container
Registry. A server pulls the one for its processor.

The server uses the same `compose.yaml` as development, plus a small `compose.prod.yaml` with
only the differences.

The image is public, like the code. A check reads every layer and fails if it holds a file of
ours that git does not track, or anything that looks like a profile, prompt, resume, dump or
`.env`. Those stay on the server, outside the image.

## Consequences

- What runs on the server is exactly what the checks tested.
- Settings cannot drift between two full compose files; the server needs both files.
- Both builds must pass, so a package without an arm64 version blocks publishing.
- The GitLab pipeline, run by hand, still tests amd64 only and publishes nothing.

## Alternatives considered

- **Emulating arm64 on an amd64 runner:** one job, but several times slower, and it does not
  prove that the image starts on a real ARM machine.
- **A complete, separate production compose file:** easier to read alone, but every new setting
  would have to be added twice.
- **A private image:** the server would need a registry password, and the image holds nothing
  that is not in the public repository.
