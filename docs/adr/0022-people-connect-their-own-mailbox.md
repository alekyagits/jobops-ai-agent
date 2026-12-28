# 0022: People connect their own mailbox

- **Status:** Accepted
- **Date:** 2026-12-28
- **Jira:** JOB-147

## Context

The tracker suggests the next stage from the replies companies send (JOB-117 to JOB-121). It read
one mailbox, named in `.env`, which always belongs to `JOBOPS_USER`. Everyone else moved their jobs
by hand, and would have had to give their mail password to the person who runs the server.

## Decision

- Each user connects a mailbox on the page **Job mailbox**, with a Google app password. The sign-in
  is tried first, and nothing is saved when it is refused.
- **The page asks for the address used for job applications** and suggests the one on the resume.
  It is often another than the address a person signs in to JobOps with.
- **Only Gmail**, at a fixed server. If users could name the server, they could make JobOps connect
  to any address, also inside the server's own network.
- The app password is encrypted with `JOBOPS_SECRET_KEY`, like the authenticator secrets. The page
  never shows it again. The database roles for people and for the admin cannot read it.
- What does not look like an app password is refused before it is sent, so nobody hands over the
  password of their Google account by mistake. Five tries in 15 minutes are the limit.
- The hourly check reads each mailbox as its user. One that fails does not stop the others, and its
  page says what to do.
- Disconnecting deletes the password. So does ending someone's access.
- The mailbox in `.env` still works. It is not read once `JOBOPS_USER` connects one on the page.

## Consequences

- An app password opens the whole mailbox, not only job emails. The page says so and suggests a
  separate account to those who mind.
- **The person who runs the server could read the passwords**, because the worker has to. The page
  says that too. A copy of the database or a backup alone is not enough.
- With another `JOBOPS_SECRET_KEY`, everyone has to connect again.
- The worker needs `JOBOPS_SECRET_KEY` now, as the app already did.
- Mailboxes are read one after another. That is fine for a few users, not for hundreds.

## Alternatives considered

- **Sign in with Google for Gmail:** no app password, and it could be limited to reading. But for an
  app that Google has not reviewed, this access ends after seven days, and the review is long and
  can cost money.
- **A second mailbox in `.env`:** quick for one person, but whoever runs the server would hold the
  password in plain text and would have to make every change.
- **Forwarding to one shared mailbox:** JobOps would have to guess whose email it is, and a wrong
  guess shows one person's email to another.
