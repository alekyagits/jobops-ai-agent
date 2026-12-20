# 0009: A helper on the laptop starts the agent for a click

- **Status:** Accepted
- **Date:** 2026-12-20
- **Jira:** JOB-79

## Context

Tailoring a resume meant opening an agent session and typing the job's number. A button on
the job should do it. The web app runs in a container and cannot call an agent session
([ADR 0005](0005-one-interface-for-llm-work.md)), and the agent's command line is installed
and signed in on the person's own computer, outside the containers.

## Decision

- A click saves a row in `tailor_request`: waiting, working, done or failed. One row per
  profile and job, so a second click changes nothing while the first is under way.
- `make tailor-helper` runs on the computer itself. It takes the oldest waiting request,
  starts the command in `JOBOPS_TAILOR_COMMAND` for that one job, and records the result.
- The agent still gets its task and saves the resume through the MCP server, so every check
  stays as it is. A request is done only when a new resume is in the database, whatever the
  agent says.
- One resume at a time, with a limit of 15 minutes.
- The job description is untrusted. The agent starts in an empty folder, with a config that
  names only the JobOps server and without `*_API_KEY` variables. The command has to switch
  off its other tools, since only the agent itself can do that.

## Consequences

- Nothing happens while the helper is not running. The page says so after 20 seconds.
- This is a queue, which ADR 0005 avoided. That still holds for scoring, where the open work
  follows from the scores. A click does not follow from anything else in the database.
- If the computer stops during a resume, the request counts as failed after 16 minutes and
  can be asked for again. It does not restart by itself, so no usage is spent unasked.
- Any agent with a command line that reads its task from standard input can be used.

## Alternatives considered

- **A scheduled agent session that looks for requests:** nothing to install, but slow, and
  every look costs usage even when nothing waits.
- **A model API:** no helper needed, but it is paid per resume, which Phase 1 rules out.
- **The agent inside the container:** its sign-in would have to be copied into the container.
