# Runbook: Switch on sign-in, or someone cannot sign in

- **Applies to:** `jobops.accounts`, `jobops.web.sign_in`, the MCP server's keys
- **Last checked:** 2026-12-25 (JOB-101)

## Symptoms

- You want each user to sign in, or you are about to put JobOps on a server.
- Google shows an error, or JobOps says "This Google account is not invited".
- An agent gets `JobOps refused this call`.

## Switch it on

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

An address must be a Gmail one, or belong to a company that uses Google for its email. Google
does not vouch for others, so JobOps refuses them.

## Give a user's agent its key

`JOBOPS_MCP_TOKEN` in `.env` belongs to the user in `JOBOPS_USER`. Everyone else gets a key:

```sh
make agent-key NAME=bela          # shown once; an earlier key stops working
make agent-key NAME=bela OFF=1    # cancel it
```

The agent sends it as `Authorization: Bearer <key>` and reaches only that user's data.

## Check

```sh
make users                                          # who is invited, and who is signed in
docker compose logs app --since 10m | grep sign-in  # why a sign-in failed
```

## Fix

| What you see | What to do |
| --- | --- |
| Google: `redirect_uri_mismatch` | The address under **Authorized redirect URIs** is not exactly `JOBOPS_APP_URL` plus `/sign-in/google/callback` |
| Google: `access_denied`, "has not completed the verification process" | Add the address under **Audience**, **Test users** |
| Google: `invalid_client`; JobOps: "Google did not accept this sign-in" | Copy the client id and secret again, then `make up` |
| "This Google account is not invited" | `make users` shows the invited addresses; use the main address of the account, not an alias |
| The same, for a user who signed in before | They use another account now. `make uninvite NAME=...`, then invite them again |
| "This sign-in took too long or began in another window" | Start again from the sign-in page; the browser must accept cookies |
| The app does not start | Its log names the setting: both Google values, `JOBOPS_MCP_TOKEN` and, off this computer, an `https://` address are needed |

## A lost laptop or a key in the wrong hands

```sh
make sign-out NAME=bela           # ends every session of this user at once
make agent-key NAME=bela          # replaces their key
make uninvite NAME=bela           # no sign-in and no key; the data stays
```

For `JOBOPS_MCP_TOKEN`, delete the line in `.env` and run `make agent NAME=...`. If the client
secret leaked, add a new one under **Clients** at Google, put it in `.env`, run `make up`, then
delete the old one.

Sessions also end by themselves: after 7 days without a visit, and after 30 days in any case.
The database holds only hashes of session tokens and keys, so a backup does not let anyone in.

## Verify

Open JobOps in a private window: it shows the sign-in page. After signing in, your name and
**Sign out** are at the top, and `make users` counts one more browser.

## Related

- [ADR 0012: Sign in with Google](../adr/0012-sign-in-with-google.md)
- [ADR 0011: Keep people apart in the code and in the database](../adr/0011-keep-people-apart-in-the-database.md)
