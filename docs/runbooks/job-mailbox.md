# Runbook: Connect the job mailbox, or it is not read

- **Applies to:** `jobops.mailbox`, the worker's hourly check, `make mail-check`
- **Last checked:** 2026-12-24 (JOB-120)

## Symptoms

- You want JobOps to read the replies companies send you.
- The worker logs `the job mailbox was not read`.
- A company's email is in the mailbox but not in JobOps.

## What JobOps does with the mailbox

It reads a **separate** mailbox that holds nothing but job emails, so it never sees your personal
mail. The folder is opened read-only: messages stay unread and in place, and nothing is sent,
moved or deleted. JobOps stores four things in the `job_email` table: the sender, the subject, the
arrival date and the message id. They are in your backups too. The text is read only to find out
which application the email is about and what it means, and is never stored or logged.

The worker checks when it starts and at 10 minutes past every hour. It goes on after the last
message it stored, so it catches up after days off. The first check goes back 30 days. One check
reads at most 200 messages.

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
| `0 new` but an email is missing | It was not forwarded | Check the forwarding filter and the spam folder |

## Fix

### Set it up with Gmail

Any provider with IMAP over TLS works. These steps are for a new Gmail account.

1. Create a new Gmail account for job emails only. Switch on **2-Step Verification** for it.
2. At https://myaccount.google.com/apppasswords create an app password named JobOps.
3. Put these in `.env`, never in the repository or a chat:

   ```sh
   JOBOPS_MAIL_HOST=imap.gmail.com
   JOBOPS_MAIL_USER=the new address
   JOBOPS_MAIL_PASSWORD=the app password
   ```

4. In your **main** Gmail: Settings, **Forwarding and POP/IMAP**, **Add a forwarding address**.
   Enter the new address. Google sends a code to the new mailbox; type it in. Leave **Disable
   forwarding** selected, or all your mail is sent on.
5. Still in your main Gmail, make a filter: Settings, **Filters and blocked addresses**, **Create a
   new filter**. Put this in **Has the words**, then choose **Forward it to** the new address:

   ```text
   {from:greenhouse.io from:greenhouse-mail.io from:lever.co from:ashbyhq.com from:workable.com from:workablemail.com from:keka.com subject:"your application" subject:"application received" subject:interview}
   ```

   Compare it with the emails you already have, and add the companies that write from their own
   address. An email the filter misses can be forwarded by hand.
6. Run `make mail-check`. When it works, set `JOBOPS_MAIL_ENABLED=true` and run `make up`.

### Switch it off

Set `JOBOPS_MAIL_ENABLED=false` and run `make up`. To take the access away for good, delete the app
password in the new Google account. What was stored stays until you delete it:

```sh
docker compose exec db psql -U jobops -d jobops -c "DELETE FROM job_email"
```

While the messages are still in the mailbox and the check is on, those of the last 30 days are
stored again.

## Verify

`make mail-check` prints how many messages were new; a second run prints `0 new`. The message is
still unread in the mailbox. After `make up` the worker logs `mailbox checked`.

## Related

- [Catch-up](catch-up.md): the worker's other schedules.
- [Back up and restore](backup.md)
- Code: `src/jobops/mailbox.py`, `src/jobops/mail_matching.py`,
  `src/jobops/mail_meaning.py`, `src/jobops/worker.py`.
