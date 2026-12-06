# JobOps

Job pipeline agent, Phase 1: finds junior-to-mid Software, DevOps/SRE and Automation roles in
Hyderabad, Bangalore and remote India, ranks them per profile with explained scores, tracks
applications and drafts tailored resumes. Runs locally; LLM work happens in an agent session
over MCP.

> Work in progress. Architecture, setup and screenshots land with M6.

## Development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync                          # create .venv and install dev tools
uv run pre-commit install        # enable git hooks
uv run pre-commit run --all-files
uv run pytest
```
