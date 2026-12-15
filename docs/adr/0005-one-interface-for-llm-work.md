# 0005: One interface for all LLM work, done by an agent session over MCP

- **Status:** Accepted
- **Date:** 2026-12-15
- **Jira:** JOB-41

## Context

The pre-score ranks postings with rules. M4 adds a second score with reasons, and M5 drafts
tailored resumes; both need a language model. In Phase 1 no model is hosted and no API is
paid for: an agent session the user already has does the work over MCP. A hosted version
would call a model API instead, for example through LiteLLM.

The two work in opposite directions. An API answers when we call it. An agent session
cannot be called: it connects when the user starts it, and asks for work.

## Decision

- All LLM work goes through `jobops.llm`. Scoring and tailoring describe their work as an
  `LLMJob` and get a backend from `make_backend`. They import no concrete backend and no
  model SDK; a test enforces it.
- An `LLMJob` has instructions and a result type (a Pydantic model), and can list its
  pending tasks, load the context of one and save a result.
- An `LLMBackend` connects jobs to a model. `work(kind, limit)` gets tasks done or reports
  them as waiting. `AgentMCPBackend` always reports them as waiting; the session pulls
  them with `pending` and `task` and returns results through `accept`.
- `accept` is the only way in for a result. It validates against the job's result type,
  so every backend applies the same rules, and a bad result is rejected with the fields
  that are wrong and not saved.
- Pending work is derived from the database, not kept in a queue.
- Every result carries its author: agent and model.
- Posting text is untrusted. A task keeps `instructions` and `context` apart, and a
  backend must present the context as data.

## Consequences

- Adding an API backend means one subclass whose `work` loops over the pending tasks, and
  a setting for `make_backend` to choose by. Jobs do not change.
- A session can stop halfway and the rest stays pending. Nothing happens until a session
  runs, so the UI must fall back to the pre-score.
- Two sessions at once can do the same task twice; the later result wins or is refused,
  as the job decides. With one user that is acceptable.
- Separating instructions from context lowers the risk of prompt injection but does not
  remove it. Validation limits what a misled model can store.

## Alternatives considered

- **`complete(prompt) -> text`:** the usual shape, but an agent session cannot be called,
  so scoring code would need a second path for it.
- **A task table as a queue:** survives restarts too, but it duplicates what the scores
  already say and must be kept in step with changed and closed postings.
- **LiteLLM now:** needs a paid key or a hosted model, which Phase 1 rules out.
