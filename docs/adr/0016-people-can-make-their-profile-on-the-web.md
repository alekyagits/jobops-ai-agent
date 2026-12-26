# 0016: People can make their profile on the web

- **Status:** Accepted
- **Date:** 2026-12-25
- **Jira:** JOB-126, changed by JOB-129

## Context

A profile with its experience bank came only from a YAML file on the computer that runs JobOps.
New users have no access to that computer. They have uploaded a resume
([ADR 0015](0015-uploaded-resumes-are-read-in-a-process-of-their-own.md)), but its text alone is
not a bank: every line of a tailored resume must cite an entry of it.

## Decision

- **Rules read the resume, and the person corrects the result.** They look for headings, dates and
  known words. What they cannot tell stays empty: "2023 - 2025" names no months, so the person is
  asked for them. A language model can fill in the same draft later.
- **Nothing is used before Confirm.** Until then there is only a draft.
- **The profile is the same as one from a file**, checked by the same models, so scoring and
  tailoring need no second way.
- **The base resume is written from the confirmed details**, without contact details. With the
  upload itself as the base, something the person removed could come back in an application.
- **An entry's id is made from its content.** The same text keeps its id, and an id never comes to
  mean another text.
- **A profile has one home.** One from a file opens on the web too, filled in from what it holds
  (JOB-129). Confirming moves its home to the web. From then on `make profiles` reads only the base
  resumes that the file names, never the details. What the page does not show stays with its entry:
  ids, the skills and numbers of a point, skill levels, issuers, weights.
- **The database role of a person may now write their own profile, bank and base resumes.** The
  policies of [ADR 0011](0011-keep-people-apart-in-the-database.md) hold for writing too.

## Consequences

- Unusual layouts need more correcting, such as two columns or a job without dates.
- The layout and wording around the details in the uploaded file are not used.
- All roles share one base resume. A profile file can still have one per role.

## Alternatives considered

- **A YAML file per user, written by the app:** two copies of the truth, and files have no
  row-level security.
- **Waiting for a language model:** better drafts, but no new user could start until then, and the
  person would have to check the result all the same.
