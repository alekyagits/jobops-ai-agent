"""Set JOBOPS_AGENT in .env, leaving every other line as it is (`make agent NAME=...`)."""

from __future__ import annotations

import re
import sys
from pathlib import Path


def set_agent(env: str, name: str) -> str:
    """``env`` with exactly one JOBOPS_AGENT line, set to ``name``."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise ValueError("NAME must be lowercase letters, digits and dashes, or off")
    line = f"JOBOPS_AGENT={name}"
    kept = [x for x in env.splitlines() if not re.match(r"\s*(export\s+)?JOBOPS_AGENT\s*=", x)]
    return "\n".join([*kept, line]) + "\n"


def main() -> None:
    path = Path(".env")
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        text = set_agent(path.read_text(encoding="utf-8"), name)
    except FileNotFoundError:
        sys.exit("no .env here: copy .env.example to .env first")
    except ValueError as exc:
        sys.exit(f"{exc}, for example: make agent NAME=my-agent")
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"MCP server: {'off' if name == 'off' else f'on for {name} only'}")


if __name__ == "__main__":
    main()
