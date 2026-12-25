# 0012: Sign in with Google, and keep sessions in the database

- **Status:** Accepted; [ADR 0013](0013-passwords-with-an-activation-link.md) adds passwords
- **Date:** 2026-12-25
- **Jira:** JOB-101

## Context

JobOps gets a second user and will move from one computer to a server. It holds resumes,
applications and job emails, so it has to know who is asking. There are only a few users, all
known in advance.

## Decision

- **Google signs people in** (OpenID Connect, authorization code flow with PKCE, `state` and
  `nonce`). JobOps stores no password and no Google token, and asks for the address only.
- **By invitation.** `make invite` ties a Google address to a user. The first sign-in stores the
  account's permanent id, and from then on only the id counts. Addresses that Google does not
  hand out itself are refused.
- **Sessions are rows in the database.** The cookie holds a random token and the table its hash.
  A session ends after 7 days without a visit, after 30 days in any case, and at once on signing
  out. The cookie is `HttpOnly`, `SameSite=Lax` and, over HTTPS, `Secure` with the `__Host-`
  prefix. The same-site check on every button stays.
- **One key for each user's agent**, also stored as a hash. `JOBOPS_MCP_TOKEN` stays the key of
  `JOBOPS_USER`. A wrong or cancelled key is refused even where no key is needed.
- **Sign-in is optional on one computer only.** With any other host name the app does not start
  without sign-in and an `https://` address.

## Consequences

- Pages find the person in the session, and the database rules of
  [ADR 0011](0011-keep-people-apart-in-the-database.md) apply to them as before.
- Every page costs one more small query. In return, signing out works at once and everywhere.
- Nobody can sign in while Google is down; existing sessions go on.
- The signature of Google's ID token is not checked, because the token comes straight from Google
  over TLS, which the standard allows. That saves a library for signed tokens. It must change if
  a token ever arrives another way.
- The mailbox, the tailor helper and `make profiles` still work for `JOBOPS_USER`.

## Alternatives considered

- **Email and password:** safe storage, a limit on wrong guesses, a second factor and password
  resets by email would all be ours to build and guard.
- **A login service (Auth0, Clerk, Supabase Auth, WorkOS):** more ways to sign in, but one more
  account, secret and dependency for two users.
- **Signed cookies without a table:** no query, but signing out would not end a copied cookie.
