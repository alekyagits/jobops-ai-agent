# Runbook: Switch on sign-in, or someone cannot sign in

- **Applies to:** `jobops.accounts`, `jobops.credentials`, `jobops.second_step`, `jobops.outbox`,
  `jobops.web.sign_in`, the MCP server's keys
- **Last checked:** 2026-12-26 (JOB-128)

## Symptoms

- You want each user to sign in, or you are about to put JobOps on a server.
- Google shows an error, or JobOps says "This Google account is not invited".
- The activation or reset email does not arrive.
- An agent gets `JobOps refused this call`.

## Switch it on

There are two ways to sign in, and you can use one or both: **with Google**, and **with a
password**. Both need an account, from an invite or a request you accepted, and both then ask for a code from an authenticator app.

First create the key that protects the authenticator secrets. With sign-in on, the app does not
start without it:

```sh
make secret-key
```

It adds `JOBOPS_SECRET_KEY` to `.env`. **Keep a copy in a password manager.** It is not in the
database backups, and without it everyone has to connect their app again.

### With Google

You need a Google account to manage the sign-in; it costs nothing.

1. Open <https://console.cloud.google.com/projectcreate> and create a project, such as `jobops`.
2. Open **Google Auth Platform** (<https://console.cloud.google.com/auth/overview>) and press
   **Get started**. App name `JobOps`, your address as support and contact email, audience
   **External**.
3. Under **Audience**, leave the app in **Testing** and add the Google address of every user as
   a **test user**. Only they can sign in, also as far as Google is concerned.
4. Under **Clients**, press **Create client**, type **Web application**. Add this under
   **Authorized redirect URIs**, exactly:
   - on your computer: `http://127.0.0.1:8000/sign-in/google/callback`
   - on a server: `https://<your host name>/sign-in/google/callback`
5. Copy the client id and the client secret into `.env`. Keep the secret out of chats and commits:

   ```sh
   JOBOPS_GOOGLE_CLIENT_ID=...apps.googleusercontent.com
   JOBOPS_GOOGLE_CLIENT_SECRET=...
   ```

6. `JOBOPS_MCP_TOKEN` must be set too; `make agent NAME=my-agent` creates it when it is missing.
7. Restart, then invite the users. The first user is called `owner` and has all earlier data:

   ```sh
   make up
   make invite NAME=owner EMAIL=<your address>
   make invite NAME=bela EMAIL=<their address>
   ```

Open <http://127.0.0.1:8000>: it asks you to sign in.

### With a password

JobOps sends an activation link when someone signs up, so it needs an account to send from. With
Gmail:

1. Turn on 2-Step Verification for that account: <https://myaccount.google.com/security>.
2. Create an app password named `JobOps sending`: <https://myaccount.google.com/apppasswords>.
3. Put it in `.env`, without its spaces. Keep it out of chats and commits:

   ```sh
   JOBOPS_SMTP_HOST=smtp.gmail.com
   JOBOPS_SMTP_USER=<the sending address>
   JOBOPS_SMTP_PASSWORD=...
   ```

4. Restart, then try it: `make up` and `make email-test TO=<your address>`.

An invited user then opens **Sign up**, picks a password for JobOps, opens the link in the email
and types the password once more. The link leads to `JOBOPS_APP_URL`: while that is
`http://127.0.0.1:8000`, it works only in a browser on the computer JobOps runs on.

### Addresses for Google

With Google, an address must be a Gmail one, or belong to a company that uses Google for its
email. Google does not vouch for others, so JobOps refuses them.

## The authenticator app

After the first sign-in, JobOps shows a QR code. The user scans it with Google Authenticator or
a similar app, types the 6-digit code, and saves the 10 backup codes, which are shown only once.
From then on every sign-in asks for a code. Agents are not affected: they use their key.

- **Phone lost:** sign in with a backup code. Each works once.
- **Phone and backup codes lost, or a new phone:** make sure that it is really this user who is
  asking, then let them connect a new app. It signs them out everywhere:

  ```sh
  make new-phone NAME=bela
  ```

## The Users page

An admin has a **Users** link in the account menu (the round button at the top right) of every page. The first user, `owner`, is one. The page
shows each account, who is signed in, who waits for an answer, and the latest changes. It does not
show anybody's resume, applications, notes or emails.

- **Someone asks to join:** they press **Sign up**, open the link in their email and type their
  password once more. Then they appear under **Waiting for your answer**. Accept only people you
  know. They get an email when you accept, and none when you refuse.
- **Invite someone:** they sign up with that address and do not wait.
- **Remove access:** needs a code from your own authenticator. They are signed out at once. Their
  data is deleted after 60 days. If they ask again before that with the same address and you
  accept, they have everything back.
- **New authenticator:** the same as `make new-phone`, and also needs your code.

Only a command makes someone an admin or takes it away, and the last admin stays one:

```sh
make admin NAME=bela
make not-admin NAME=bela
```

To let only invited people sign up, put `JOBOPS_OPEN_SIGN_UP=false` in `.env` and run `make up`.

## A new user's first pages

A user without a profile sees **Get started**: they pick a country, places and ways to work, then
upload one resume (Word or PDF, up to 5 MB). JobOps keeps only its text. They can pick from the
countries in `JOBOPS_REGIONS` and the places in `JOBOPS_TARGET_LOCATIONS`, or the ones each country
brings along.

The third page shows what JobOps read from the resume. The user corrects it and presses **Confirm**;
that makes their profile and scores the stored jobs. Later they change it under **My details**.

A new resume can be uploaded there at any time. It is not in use until they press **Confirm** on the
same page. It adds to the profile: skills, points, jobs and projects that the new file does not
mention stay, and so do the roles, years and visa answer. The page says what stayed. Points that
seem to say the same in other words are shown side by side, and the user picks which to keep.

Someone whose only profile comes from a file has **My details** as well, filled in from it. When they
confirm, the details are kept on the web: later edits to the file do not count, and `make profiles`
reads only its `base_resumes`. To go back to the file, which drops what was changed on the web, run
this with the profile's name in both places, then `make profiles`:

```sql
UPDATE profile SET source_file = 'asha.yaml' WHERE slug = 'asha';
```

If a file is refused, the page says why. For "cannot be read", saving it again from Word helps.

## Give a user's agent its key

`JOBOPS_MCP_TOKEN` in `.env` belongs to the user in `JOBOPS_USER`. Everyone else makes a key
themselves, under **Agent access** in the account menu. It asks for a code from their authenticator
and shows the key once; **Cancel the key** ends it at once. Both are in the record of changes on the
Users page. The commands do the same for someone who cannot sign in:

```sh
make agent-key NAME=bela          # shown once; an earlier key stops working
make agent-key NAME=bela OFF=1    # cancel it
```

The agent sends it as `Authorization: Bearer <key>` and reaches only that user's data. For the
**Tailor resume** button of that user, start a helper that asks for the key:

```sh
make tailor-helper KEY=1
```

A helper works for one user, so two users need two windows. It stops when its key is cancelled.

## Check

```sh
make users                                          # who is invited, and who is signed in
docker compose logs app --since 10m | grep -E "sign-in|email"  # what went wrong
```

## Fix

| What you see | What to do |
| --- | --- |
| Google: `redirect_uri_mismatch` | The address under **Authorized redirect URIs** is not exactly `JOBOPS_APP_URL` plus `/sign-in/google/callback` |
| Google: `access_denied`, "has not completed the verification process" | Add the address under **Audience**, **Test users** |
| Google: `invalid_client`; JobOps: "Google did not accept this sign-in" | Copy the client id and secret again, then `make up` |
| Someone asked to join and is not on the Users page | They have to open the link in the email first, within 30 minutes. After many requests at once, ask them to sign up again 15 minutes later |
| "This Google account is not invited" | `make users` shows the invited addresses; use the main address of the account, not an alias |
| The same, for a user who signed in before | They use another account now. `make uninvite NAME=...`, then invite them again |
| No activation or reset email | Look in spam. Then check `make users` for the address, `make email-test TO=...`, and the log for `an email was not sent` |
| "This link was used already or is older than 30 minutes" | Sign up again, or ask for a new link |
| "Too many tries" | Wait 15 minutes. For a password, Google or **Forgot your password?** works meanwhile |
| "Too many tries" on every sign-in page, for everyone | One computer sent 60 forms in 15 minutes. Behind a proxy, set `JOBOPS_PROXY_IPS`, or all visitors count as one ([security check](../verification/security-check.md)) |
| "This code is wrong or was used already" | Wait for the next code. If all are wrong, set the phone's clock to automatic |
| "Your authenticator cannot be checked" | `JOBOPS_SECRET_KEY` changed. Put the old key back, or run `make new-phone` for every user. They also have to connect their mailbox again |
| "This sign-in took too long or began in another window" | Start again from the sign-in page; the browser must accept cookies |
| The app does not start | Its log names the setting: both Google values, `JOBOPS_MCP_TOKEN`, `JOBOPS_SECRET_KEY` and, off this computer, an `https://` address are needed |

## A lost laptop or a key in the wrong hands

```sh
make sign-out NAME=bela           # ends every session of this user at once
make new-phone NAME=bela          # the same, and the lost phone no longer gives valid codes
make agent-key NAME=bela          # replaces their key
make uninvite NAME=bela           # no sign-in and no key; the data is deleted after 60 days
```

For `JOBOPS_MCP_TOKEN`, delete the line in `.env` and run `make agent NAME=...`. If the client
secret leaked, add a new one under **Clients** at Google, put it in `.env`, run `make up`, then
delete the old one.

Sessions also end by themselves: after 7 days without a visit, and after 30 days in any case.
The database holds only hashes of session tokens and keys, so a backup does not let anyone in.

## Verify

Open JobOps in a private window: it shows the sign-in page. After the code, your name and
**Sign out** are in the account menu at the top right, and `make users` counts one more browser.

## Related

- [ADR 0017: An admin decides who joins](../adr/0017-an-admin-decides-who-joins.md)
- [ADR 0016: People can make their profile on the web](../adr/0016-people-can-make-their-profile-on-the-web.md)
- [ADR 0015: Uploaded resumes are read in a process of their own](../adr/0015-uploaded-resumes-are-read-in-a-process-of-their-own.md)
- [ADR 0014: A code at every sign-in](../adr/0014-a-code-at-every-sign-in.md)
- [ADR 0013: Passwords with an activation link](../adr/0013-passwords-with-an-activation-link.md)
- [ADR 0012: Sign in with Google](../adr/0012-sign-in-with-google.md)
- [ADR 0011: Keep people apart in the code and in the database](../adr/0011-keep-people-apart-in-the-database.md)
