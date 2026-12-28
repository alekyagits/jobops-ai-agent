# Runbook: The tailor helper on a server

- **Applies to:** `compose.helper.yaml`, `scripts/server/helper.sh`, `jobops.tailor_helper`
- **Last checked:** 2026-12-28 (JOB-146)

## Symptoms

- You want **Tailor resume** and the resume chat to work with your computer off.
- The page says "The agent is not signed in, or its sign-in has ended."
- A resume keeps waiting, and the `?` beside it says that nothing is picking it up.

Only accounts of the person whose subscription it is may use it
([ADR 0021](../adr/0021-the-helper-runs-on-the-server.md)).

## Set it up

On the server, in the JobOps folder:

1. Install the agent's program, its system user and `/etc/jobops-helper`:

   ```sh
   sudo scripts/server/helper.sh install
   ```

2. On your own computer, run `claude setup-token` and sign in. It shows a token once. Then store
   it on the server; what you paste stays hidden:

   ```sh
   sudo scripts/server/helper.sh token
   ```

   It prints the day the token ends. **Put a reminder in your calendar 30 days before that.**

3. In JobOps, sign in as the second account and make a key under **Agent access**. The old key of
   that account stops working. Store the new one:

   ```sh
   sudo scripts/server/helper.sh key usa
   ```

4. In `.env`, add the file to `COMPOSE_FILE`. `JOBOPS_AGENT` must not be `off`:

   ```sh
   COMPOSE_FILE=compose.yaml:compose.prod.yaml:compose.helper.yaml
   ```

5. Check, then start:

   ```sh
   sudo scripts/server/helper.sh check
   docker compose up -d --wait
   ```

6. Stop every other helper for these accounts, and any tunnel to the server's database.

`JOBOPS_HELPER_MODEL` in `.env` picks the agent's model (default `opus`).

## Check

```sh
sudo scripts/server/helper.sh check
docker compose ps
docker compose logs --tail 50 helper-owner helper-usa
```

Grafana has the same lines, also from before an update: see [telemetry](telemetry.md). A resume or
chat answer that failed is an error there and in the dashboard's list of warnings and errors.

| You see | Meaning |
| --- | --- |
| `Working for usa.` | The key is right and it waits for clicks |
| `this agent key is wrong or was cancelled` | Make a new key and store it (step 3) |
| `the key file ... cannot be read` | Store the key (step 3) |
| `Not logged in`, `Failed to authenticate` | The token is missing, wrong or has ended (below) |
| `limit` with a time | The subscription's limit is reached; ask again after that time |

## Fix

**Replace the token**, at the latest when `check` fails in its last 30 days: repeat step 2, then

```sh
docker compose restart helper-owner helper-usa
```

**Replace the key:** repeat step 3, then `docker compose restart helper-usa`.

**Update JobOps:** as always, `docker compose pull` and `docker compose up -d --wait`. The helpers
use the same image.

**Update the agent's program:** in `scripts/server/helper.sh`, change `VERSION` and both
checksums; the file says where they are published. After the merge, run `helper.sh install` on the
server and restart both helpers.

**Move to another server:** repeat the setup there. Make a new token rather than copying the old
one, and cancel the old one in the settings of the subscription's account.

**Go back to a helper on your computer:** on the server, stop both and take
`compose.helper.yaml` out of `COMPOSE_FILE`; otherwise the next update starts them again:

```sh
docker compose stop helper-owner helper-usa
```

## Verify

With no helper running anywhere else, sign in to each account, choose **Tailor resume** on a job,
and write one message in **Change this resume**. Then restart the server and do it again.

## Related

- [ADR 0021](../adr/0021-the-helper-runs-on-the-server.md) and
  [ADR 0009](../adr/0009-a-helper-starts-the-agent.md)
- [sign-in](sign-in.md), for agent keys
