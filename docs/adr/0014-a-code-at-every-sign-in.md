# 0014: A code from an authenticator app at every sign-in

- **Status:** Accepted
- **Date:** 2026-12-25
- **Jira:** JOB-123

## Context

A password can be stolen or guessed, and a reset link makes someone's mailbox as good as the
password ([ADR 0013](0013-passwords-with-an-activation-link.md)). JobOps holds resumes,
applications and emails from companies, so one of them must not be enough.

## Decision

- **Every sign-in has two steps:** a password or Google, then a 6-digit code (RFC 6238). It is
  not optional, and it is also asked after Google and after a password reset.
- **The first step opens nothing.** It makes a *pending* sign-in, kept in its own table for 10
  minutes. The code that checks sessions does not know that table, so it cannot mistake one for
  the other.
- **The secret of a new app belongs to one pending sign-in** until a code confirms it. If two
  browsers show a QR code, neither learns the secret that the other one connected.
- **Secrets are encrypted** (Fernet) with `JOBOPS_SECRET_KEY`, which is only in `.env`. With
  sign-in on, the app does not start without it.
- **A code works once**, and 5 tries are allowed for each user in 15 minutes, however often the
  first step is repeated.
- **Ten backup codes**, stored as hashes, each work once. A user without phone and codes needs
  `make new-phone` on the computer JobOps runs on. There is no way back by email, because that
  would make the mailbox enough again.
- **The QR code is drawn by the app** (`segno`), so the secret goes to no other website.

## Consequences

- Everyone signs in again after the update, because earlier sessions had no code.
- `JOBOPS_SECRET_KEY` needs its own copy, outside the database backups. Without it, everyone
  connects their app again.
- Someone who has a user's password before that user's first sign-in can connect their own app.
  `make users` shows who has one, and `make new-phone` removes it.
- A code can still be given away on a fake website. Passkeys would prevent that.

## Alternatives considered

- **Codes by email or text message:** the mailbox again, or a paid service; both are easier to
  intercept.
- **Passkeys:** stronger, but they need the final address of the server first.
- **"Trust this browser":** more comfortable, but a session already lasts up to 30 days.
