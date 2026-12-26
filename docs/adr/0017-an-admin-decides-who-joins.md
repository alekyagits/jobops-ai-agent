# 0017: An admin decides who joins

- **Status:** Accepted
- **Date:** 2026-12-26
- **Jira:** JOB-128

## Context

Accounts were managed only with commands on the computer that runs JobOps, and only someone who
was invited could sign up. Other people should be able to ask by themselves, and someone has to
decide, without seeing what the users keep in JobOps.

## Decision

- **Anyone may ask, and nobody gets in without a yes.** A sign-up from an unknown address becomes a
  *request*, in a table of its own that no sign-in looks at. The admin sees it only after the link
  in the email was opened and the password typed again, or after Google vouched for the address.
  `JOBOPS_OPEN_SIGN_UP=false` goes back to invites only.
- **The Users page has a database role of its own**, `jobops_admin`. It reaches accounts, requests,
  the record of changes and the country of a profile. It has no rights on resumes, applications,
  notes or emails, and cannot read a password hash or an authenticator secret.
- **The page cannot make an admin or change an address**, because its role may not write those
  columns. `make admin` and `make not-admin` do the first. A new address would hand one person's
  data to another, so only `make invite` can do it, for an account that is open.
- **There is always an admin.** An admin's access cannot be removed before the role is taken away,
  and the last one keeps it.
- **The code is asked again** before access is removed or an authenticator reset. A browser left
  open is not enough.
- **Removing access closes the account.** Everything that lets someone in ends at once. The data
  stays for 60 days, then the daily cleanup deletes it.
- **Within 60 days the same address can come back** to its data, with the admin's yes. Another
  address never can. This is the reason to keep the data at all.
- **Every change is recorded** with who, what and whose account. A request that is refused leaves
  no address, and a deleted account no name.

## Consequences

- The sign-up page gives everyone the same answer. Limits on emails and waiting requests keep a
  flood out, so on a very bad day a real request may be dropped and has to be made again.
- Whoever controls the mailbox of a closed account can ask for it back. The admin should know who
  is asking.
- Backups made before a deletion hold the data until they are deleted themselves (14 days).
- While the Google app is in Testing, Google lets only its test users sign in, so others need a
  password.

## Alternatives considered

- **Accounts that wait inside `app_user`:** one table less, but every place that finds a user would
  have to remember the difference.
- **Deleting at once:** simpler, but a mistake could not be undone.
- **Keeping the data for good:** it is personal data nobody uses any more.
