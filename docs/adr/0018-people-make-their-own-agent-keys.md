# 0018: People make their own agent keys

- **Status:** Accepted
- **Date:** 2026-12-26
- **Jira:** JOB-102

## Context

An agent key opens one user's data (JOB-101), but only a command on the computer that runs JobOps
could make one, and the tailor helper worked only for `JOBOPS_USER`. A click on **Tailor resume** by
anybody else waited for ever.

## Decision

- Each user makes, replaces and cancels their own key on the page **Agent access**. There is one key
  per user, and the database keeps only its hash.
- **Making a key asks for a code from the authenticator**, because an open browser must not be
  enough to take a lasting way in. Cancelling asks for nothing: it only takes access away, and it may
  be urgent.
- Both go to the record of changes that the admin sees. The key itself is in no log.
- **The tailor helper can work for the user of a key.** It asks for the key with hidden typing,
  so it is not in the command history or in a file. It looks the key up before every request, takes
  only that user's requests, and hands the agent the same key, so the MCP server applies the same
  limits.

## Consequences

- A cancelled or replaced key stops at the next call of the agent, and the helper ends.
- A helper works for one user. Two users on one computer need two windows.
- The helper still reads its requests from the database, so it runs on the computer with JobOps. On
  a server, it will need to get them over HTTPS with the same key.

## Alternatives considered

- **OAuth, as the MCP specification describes:** no key to copy, but JobOps would have to be an
  authorization server, with clients, consent and refresh tokens. Too much to get right for a few
  users whose agents run on their own computers. The keys do not stand in its way later.
- **Several keys with names for each user:** useful with several agents, but JobOps answers one agent
  at a time.
- **One helper for everybody:** it would have to hold access to every user's data.
