# 0020: A chat changes a tailored resume

- **Status:** Accepted
- **Date:** 2026-12-27
- **Jira:** JOB-143

## Context

A tailored resume often needs a small change: a shorter summary, another point first. That meant
leaving JobOps for an agent session and explaining the job and the resume there again.

## Decision

- The page of a job with a tailored resume has a chat. A message is a row in `chat_turn`, which
  the helper of [ADR 0009](0009-a-helper-starts-the-agent.md) takes, beside the resume it may be
  making.
- The agent gets one text with everything: the person's base resume and experience bank, the
  job, the resume and the last ten messages. It has **no tools**, so text in a job description
  cannot make it do anything but answer. It never sees contact details.
- It answers with words and only the sections that change. JobOps puts them into the resume,
  restores the locked facts, checks every number and skill, and checks the length, as for a
  tailored resume. A refused answer goes back once.
- The result is a proposal. The page shows every line that differs, and the resume changes only
  when the person applies it. A message sent before that continues from the open proposal.
- One message at a time for each job, answered within five minutes or marked as failed.

## Consequences

- An answer takes one step of the agent, about ten seconds in a trial.
- Nothing answers while the helper is not running. The page says so after 20 seconds.
- The checks know numbers and skills, not meaning. The person still has to read the change.
- A new fact cannot come in through the chat yet: it has to be in the person's data first
  (JOB-144).
- Only `jobops.tailor_helper` knows how the agent is started. A model API can take that place
  later without changing the chat.

## Alternatives considered

- **Tools through the MCP server, as for tailoring:** several steps for each answer, so slower,
  and the agent's command would need more tools allowed.
- **A model API now:** no helper, but every message is paid for.
- **Saving at once, with an undo:** faster, but a wrong line could go out in an application.
