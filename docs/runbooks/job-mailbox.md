# Runbook: Connect the job mailbox, or it is not read

- **Applies to:** `jobops.mailbox`, `jobops.own_mailbox`, the page **Job mailbox**, the worker's
  hourly check, `make mail-check`
- **Last checked:** 2026-12-29 (JOB-149)

## Symptoms

- You want JobOps to read the replies companies send you.
- The worker logs `the job mailbox was not read` or `a connected mailbox was not read`.
- The page **Job mailbox** says "Not read".
- A company's email is in the mailbox but not in JobOps.

## Two ways to connect one

- **On the page, for everyone who signs in** ([ADR 0022](../adr/0022-people-connect-their-own-mailbox.md)):
  open the account menu, then **Job mailbox**. Use the address you apply for jobs with, not
  necessarily the one you sign in to JobOps with. The page explains the app password. Gmail only.
- **In `.env`, for `JOBOPS_USER`**, also without sign-in and with other providers: see "Set it up
  with Gmail". It is not read once that user connects a mailbox on the page.

## What JobOps does with the mailbox

It looks at the sender and subject of the messages of the last 30 days, and keeps only **job
emails**. A message is one when any of these is true:

- It names a company you applied to where the rules below look for it.
- It came from a job system such as Greenhouse, Lever, Workable or Keka.
- Its subject is about an application, an interview or an assessment.

A company you applied to also sends newsletters, account notices and job alerts. These are left out
(`src/jobops/mail_filter.py`), in two steps:

1. A subject such as "What's new", "Updates to our Terms" or "New jobs for you" is enough. The
   message is not stored, and its text is not read.
2. Otherwise the text is read. The email stays only if it came from a job system or a hiring team,
   names the job's title, or speaks of your application. If not, its `kind` becomes `other`: the
   tracker does not show it, and its sender and subject are removed. Only its place in the mailbox,
   its arrival date and its message id stay, so that it is not read again.

Nothing is stored or logged about any other message, and its text is not read. The one exception is
a message you forwarded by hand: its text is read to find who sent it first. So this can be your own
mailbox, or one you keep for job emails.

The folder is opened read-only: messages stay unread and in place, and nothing is sent, moved or
deleted. JobOps stores four things about a job email in the `job_email` table: the sender, the
subject, the arrival date and the message id. They are in your backups too. The text is read only to
find out which application the email is about and what it means, and is never stored or logged.

The worker checks when it starts and at 10 minutes past every hour. One check looks at the newest
2,000 messages at most.

## Which application an email is about

JobOps compares each email with the jobs you marked as applied. It is careful, because a wrong
match is worse than none:

| Result | When |
| --- | --- |
| Matched | The company has one application, or the email names the title of one |
| To choose | The company has several, and the email does not say which |
| Unmatched | No company you applied to is named where it counts |

The company is taken from the sender. The subject counts when it is about an application, and the
text only when the email came through a job system such as Greenhouse or Lever. For an email you
forward by hand, the company's sender in the forwarded part is used.

An acknowledgement ("we received your application") changes nothing, so you are never asked which job
it is about. When the company has several, it goes to the one you marked as applied close to when it
arrived. If no job is clearly the closest, it is listed under "Emails not linked to one job".

An unmatched email of the last 30 days is tried again after you mark a job as applied. To see the
results:

```sh
docker compose exec db psql -U jobops -d jobops -c "SELECT e.received_at::date, e.sender, e.subject, e.kind, count(c.*) AS jobs FROM job_email e LEFT JOIN job_email_candidate c ON c.job_email_id = e.id GROUP BY e.id ORDER BY e.id DESC LIMIT 20"
```

`jobs` is 1 for a match, more for a choice and 0 for unmatched.

## What an email means

`kind` in the same list is one of these. The tracker page shows the emails under "From your
emails" with the stage they lead to. Nothing changes until you click **Accept**; **Ignore** puts an
email away for good. When several jobs fit, choose the job first. Emails that fit no job have a
short list of their own, for 30 days.

| Kind | Leads to |
| --- | --- |
| `received` | No change |
| `interview`, `assessment` | Interviewing |
| `rejection` | Rejected |
| `offer` | Offer |
| `unclear` | No change: read the email yourself |
| `other` | Not shown: it is not about an application |

An acknowledgement often tells how hiring goes ("the first step is a call with a recruiter"). It is
an `interview` only when it asks you to do something, such as to pick a time.

Written rules decide, for English emails. On 23 made-up emails they had not seen, they got 19
right and called the other 4 `unclear`; all 6 rejections were right. Real emails may differ. To
teach them a new wording, add a made-up email like it to `tests/fixtures/job_emails/examples.yaml`
and widen the rules in `src/jobops/mail_meaning.py`. Never copy a real email there.

## Check

```sh
make mail-check                                  # one check now, with the settings in .env
docker compose logs worker | grep -i mailbox     # what the worker did
```

| Message | Cause | Fix |
| --- | --- | --- |
| `set JOBOPS_MAIL_... in .env` | A value is missing | Fill in the ones it names |
| `refused the sign-in` | Wrong user or password, or not an app password | Make a new app password (below) |
| `could not reach` | Wrong host or port, or no internet | Compare with your mail provider's IMAP page |
| `certificate verify failed` | Not the real server, or a program that inspects traffic | Do not go on; check the host name |
| `has no folder` | Wrong `JOBOPS_MAIL_FOLDER` | Use the folder's exact name; Gmail labels are folders |
| `unmatched` for a company you applied to | The job is not marked as applied, or the sender is unusual | Mark it as applied; it is tried again within the hour |
| An email about your application is not shown | It reads like a newsletter, or never says it is about an application | Look at the job in the company's own portal, and add a made-up email like it to `tests/test_mail_filter.py` |
| `0 new` but an email is missing | It is in another folder or older than 30 days, or nothing in it looks like a job email | Look in the spam folder; mark the job as applied; or forward the email to yourself |

For a mailbox connected on the page, `make mail-check` does nothing. The page says when it was last
read, and the log names the user's id with one of these:

| Problem | Cause | Fix |
| --- | --- | --- |
| `refused` | The app password was deleted, or the Google password was changed | The user makes a new app password and connects again |
| `unreachable` | Gmail did not answer, or IMAP is switched off for a company's address | Wait an hour. For a company's address, its Google admin has to allow IMAP |
| `unreadable` | `JOBOPS_SECRET_KEY` changed, or the worker does not have it | Put the old key back, or the user connects again |

## Fix

### Set it up with Gmail

This is the mailbox in `.env`. Any provider with IMAP over TLS works. These steps are for Gmail.

1. Use the Google account companies write to. It needs **2-Step Verification**.
2. At https://myaccount.google.com/apppasswords create an app password named JobOps. It opens the
   whole mailbox, so keep it only in `.env`, and delete it there when you stop using JobOps.
3. Put these in `.env`, never in the repository or a chat:

   ```sh
   JOBOPS_MAIL_HOST=imap.gmail.com
   JOBOPS_MAIL_USER=your address
   JOBOPS_MAIL_PASSWORD=the app password
   ```

4. Run `make mail-check`. When it works, set `JOBOPS_MAIL_ENABLED=true` and run `make up`.

To keep JobOps out of your own mailbox, make a second account for job emails instead, and forward
them there with a filter in your main one.

### Switch it off

A mailbox connected on the page: press **Disconnect** there. The one in `.env`: set
`JOBOPS_MAIL_ENABLED=false` and run `make up`. To take the access away for good, delete the app
password in the Google account. What was stored stays until you delete it:

```sh
docker compose exec db psql -U jobops -d jobops -c "DELETE FROM job_email WHERE user_id = (SELECT id FROM app_user WHERE name = 'owner')"
```

While the messages are still in the mailbox and the check is on, those of the last 30 days are
stored again.

## Verify

`make mail-check` prints how many job emails were new; a second run prints `0 new`. The message is
still unread in the mailbox. After `make up` the worker logs `mailbox checked`.

## Related

- [Catch-up](catch-up.md): the worker's other schedules.
- [Back up and restore](backup.md)
- Code: `src/jobops/mailbox.py`, `src/jobops/own_mailbox.py`, `src/jobops/mail_matching.py`,
  `src/jobops/mail_filter.py`, `src/jobops/mail_meaning.py`, `src/jobops/worker.py`.
