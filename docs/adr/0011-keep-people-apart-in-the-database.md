# 0011: Keep people apart in the code and in the database

- **Status:** Accepted
- **Date:** 2026-12-25
- **Jira:** JOB-100

## Context

JobOps is getting more than one user. Until now `?profile=` in an address chose whose data a
page showed, and an agent could name any profile. Resumes, applications and job emails are
private, so one forgotten condition in one query must not be enough to show them to someone
else.

## Decision

- A table `app_user`. Profiles and job emails belong to a user, and everything else personal
  belongs to a profile. What existed before belongs to the first user, `owner`.
- **First layer, the code.** Pages and agent tools find a profile only among the person's own.
  Someone else's profile gets the same answer as one that does not exist.
- **Second layer, the database.** Pages, tools, the mailbox check and the tailor helper use
  `engine_for(engine, user_id)`. Each of its transactions becomes the role `jobops_person` and
  names the person. Row-level security shows that role only this person's rows, and nothing
  when no person is named.
- The role gets the rights it needs and no more: it cannot change postings, or read run
  records, raw responses or the job queue. A new table is out of its reach until a migration
  grants it, and a test fails until the table is sorted.
- Postings stay shared. One that only other users added by hand is hidden, because it shows
  where they are applying.
- Scheduled runs, migrations and backups work for everybody and keep the plain engine.

## Consequences

- A query that forgets whose rows it wants finds only the person's own.
- The app still signs in to the database as the owner of the tables and steps down for each
  transaction. This protects against mistakes, not against someone who can run any SQL in the
  app. A database login of its own for the app would, and can be added with the hosting.
- Pages do a little more work: about 10 ms each with 1,700 postings.
- Roles belong to the database server and are not in a backup, so a restore creates it first.
- A person's request for a tailored resume is done by their own helper and agent only.

## Alternatives considered

- **Only conditions in the code:** no database work, but one mistake is a leak.
- **A database for each person:** the strongest separation, but every run would store the same
  postings again, and each migration and backup would be repeated.
- **A database login for each person:** passwords to create and keep, and no shared
  connections, for the same row rules.
