# JobOps

Job pipeline agent, Phase 1: finds junior-to-mid Software, DevOps/SRE and Automation roles in
Hyderabad, Bangalore and remote India, ranks them per profile with explained scores, tracks
applications and drafts tailored resumes. Runs locally; LLM work happens in an agent session
over MCP.

> Work in progress. Architecture, setup and screenshots land with M6.

## Development

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker and GNU make.

```sh
uv sync                                  # create .venv and install dev tools
git config core.hooksPath .githooks      # enable repo hooks (once per clone)
uv run pre-commit run --all-files
make test
```

## Running the stack

```sh
cp .env.example .env     # then set a real POSTGRES_PASSWORD
make up                  # app, Postgres and grafana/otel-lgtm, waits until all are healthy
make logs                # follow logs
make down                # stop (data volumes are kept)
```

| Service | URL |
| --- | --- |
| App | http://127.0.0.1:8000 (health: `/healthz`) |
| Grafana | http://127.0.0.1:3000 |
| Postgres | `127.0.0.1:5433` (change with `POSTGRES_HOST_PORT`) |
| OTLP | gRPC `127.0.0.1:4317`, HTTP `127.0.0.1:4318` |

Secrets live only in `.env`, which is git-ignored.
