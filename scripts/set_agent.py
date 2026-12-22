"""Set JOBOPS_AGENT in .env, leaving every other line as it is (`make agent NAME=...`).

When .env has no JOBOPS_MCP_TOKEN yet, one is created: a long random secret that every
agent must send to the MCP server. It is written to .env only, never printed.
"""

from __future__ import annotations

import re
import secrets
import sys
from pathlib import Path

TOKEN_LINE = re.compile(r"\s*(export\s+)?JOBOPS_MCP_TOKEN\s*=\s*(\S+)")


def set_agent(env: str, name: str) -> str:
    """``env`` with exactly one JOBOPS_AGENT line, set to ``name``."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise ValueError("NAME must be lowercase letters, digits and dashes, or off")
    line = f"JOBOPS_AGENT={name}"
    kept = [x for x in env.splitlines() if not re.match(r"\s*(export\s+)?JOBOPS_AGENT\s*=", x)]
    return "\n".join([*kept, line]) + "\n"


def with_token(env: str) -> tuple[str, bool]:
    """``env`` with a JOBOPS_MCP_TOKEN line, and whether a new token was made for it."""
    if any(TOKEN_LINE.match(line) for line in env.splitlines()):
        return env, False
    kept = [x for x in env.splitlines() if not re.match(r"\s*(export\s+)?JOBOPS_MCP_TOKEN\s*=", x)]
    line = f"JOBOPS_MCP_TOKEN={secrets.token_urlsafe(32)}"
    return "\n".join([*kept, line]) + "\n", True


def main() -> None:
    path = Path(".env")
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        text, new_token = with_token(set_agent(path.read_text(encoding="utf-8"), name))
    except FileNotFoundError:
        sys.exit("no .env here: copy .env.example to .env first")
    except ValueError as exc:
        sys.exit(f"{exc}, for example: make agent NAME=my-agent")
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"MCP server: {'off' if name == 'off' else f'on for {name} only'}")
    if new_token:
        print(
            "A new MCP token is in .env (JOBOPS_MCP_TOKEN). Add it to your agent's MCP "
            "settings as the header Authorization: Bearer <token>; the tailor helper "
            "sends it by itself."
        )


if __name__ == "__main__":
    main()
