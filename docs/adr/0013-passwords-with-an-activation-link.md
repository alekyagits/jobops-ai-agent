# 0013: Passwords with an activation link, next to Google

- **Status:** Accepted; [ADR 0014](0014-a-code-at-every-sign-in.md) adds a second step
- **Date:** 2026-12-25
- **Jira:** JOB-122

## Context

[ADR 0012](0012-sign-in-with-google.md) left passwords out, because storing, guarding and
resetting them is ours to get right. Users now want to sign up with an email address and a
password of their own, so that they do not depend on Google for every sign-in.

## Decision

- **Both ways lead to the same account**, found by the invited address. Each can be switched off.
- **An activation link proves the address.** It works once, for 30 minutes, and only together
  with the password chosen at sign-up. Otherwise a stranger could sign up with someone's address,
  and that person's click would open the account for the stranger.
- **Links only show a form.** Mail programs open links to check them, so nothing happens before a
  button is pressed.
- **Passwords are stored as scrypt hashes** (32 MB, about half a second each), from Python's own
  library. At least 12 characters; ones made of common words, the address or a year are refused.
- **Strangers learn nothing.** Every address gets the same answer and the same amount of work, and
  the email goes out afterwards. Only invited addresses get one.
- **Guessing is limited** to 10 tries for each address in 15 minutes, and emails to 5 an hour.
- **A new password ends every session**, and an email says that it was changed.
- **Emails go over SMTP** with TLS, for example from a Gmail account with an app password.

## Consequences

- A reset link is as good as the password: who can read someone's email can take over the
  account. The authenticator code (JOB-123) closes that.
- Someone can make an address wait by guessing on purpose. Google and a reset link still work.
- A flood of sign-ins from many addresses costs processor time. At most four passwords are
  checked at once; a limit for each visitor belongs in front of the app (JOB-104).

## Alternatives considered

- **Google once, then a password:** no emails to send, but no way in for someone without Google.
- **Argon2:** as good, but one more library.
- **An online check for leaked passwords:** better than a list of common words, but it tells
  another company when someone picks a password.
