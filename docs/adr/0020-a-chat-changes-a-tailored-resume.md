# 0020: A chat changes a tailored resume

- **Status:** Accepted
- **Date:** 2026-12-27
- **Jira:** JOB-143, JOB-144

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
- What the person says about their own work can become a fact: a skill, or a point of a job or
  project they have. JobOps refuses a skill or number that is not in the person's own messages,
  so a job description cannot add one. Applying the change saves the fact to the experience
  bank, and to the draft of My details, which would delete it otherwise. The jobs are then
  scored again.
- One message at a time for each job, answered within five minutes or marked as failed.

## Consequences

- An answer takes one step of the agent, about ten seconds in a trial.
- Nothing answers while the helper is not running. The page says so after 20 seconds.
- The checks know numbers and skills, not meaning. The person still has to read the change.
- JobOps cannot know whether a fact is true. The page says to apply only what is.
- `make profiles` keeps the facts of a profile that lives in a file, although the file does not
  have them. They go away under My details.
- A new job, project, degree or certificate still goes under My details.
- Only `jobops.tailor_helper` knows how the agent is started. A model API can take that place
  later without changing the chat.

## Alternatives considered

- **Tools through the MCP server, as for tailoring:** several steps for each answer, so slower,
  and the agent's command would need more tools allowed.
- **A model API now:** no helper, but every message is paid for.
- **Saving at once, with an undo:** faster, but a wrong line could go out in an application.
