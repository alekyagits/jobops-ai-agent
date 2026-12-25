# 0015: Uploaded resumes are read in a process of their own

- **Status:** Accepted
- **Date:** 2026-12-25
- **Jira:** JOB-103

## Context

Until now, resumes were files that the owner put next to JobOps. New users upload theirs. A Word
or PDF file from outside can be made to use up memory, to run forever, or to attack the library
that opens it, and a resume is about the most personal thing JobOps holds.

## Decision

- **The content decides what a file is**, not its name: `.docx` or PDF, up to 5 MB.
- **A separate process opens it** (`jobops.resume_text`). It gets the file and nothing else: no
  database password, no key. It has 1 GB of memory and 20 seconds, and on Linux it cannot write
  files. If it breaks, the person sees "cannot be read" and the app goes on.
- **A Word file is measured before it is unpacked**, because a small one can unpack to gigabytes.
- **Only the text is kept.** The file stays in memory and is gone after reading.
- **The text belongs to one person**, under the same row-level security as their other data
  ([ADR 0011](0011-keep-people-apart-in-the-database.md)). It is not logged. They can delete it.
- **Only countries in `JOBOPS_REGIONS` can be picked**, and only places whose jobs are kept, so
  nobody waits for jobs that never come.
- **Nothing is used until the person has checked it** (JOB-126). Tailored resumes may only say
  what is in the experience bank, so a reading mistake there would end up in applications.

## Consequences

- Reading takes one or two seconds, mostly to start the process. At most two run at a time.
- A scanned resume has no text. The page asks for another file; there is no text recognition.
- The process still runs as the app's user in the app's container. It could reach the network, so
  an unknown hole in a library remains a risk, though it would find no passwords in its
  environment.

## Alternatives considered

- **Reading in the app itself:** simpler, but one bad file could stop it for everyone.
- **An online service that reads resumes:** better results, but it sends the resume away.
- **Keeping the file:** useful only for its layout, which JobOps does not use.
