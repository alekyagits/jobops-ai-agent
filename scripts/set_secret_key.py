"""make secret-key: put a new JOBOPS_SECRET_KEY into .env, unless there is one.

It encrypts the authenticator secrets in the database. It is written to .env only, never
printed. Another key makes every connected authenticator useless, so an existing one stays.
"""

from __future__ import annotations

import base64
import re
import secrets
import sys
from pathlib import Path

LINE = re.compile(r"\s*(export\s+)?JOBOPS_SECRET_KEY\s*=\s*(\S*)")


def with_key(env: str) -> tuple[str, bool]:
    """``env`` with a JOBOPS_SECRET_KEY line, and whether a new key was made for it."""
    lines = env.splitlines()
    if any((m := LINE.match(line)) and m[2] for line in lines):
        return env, False
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    kept = [line for line in lines if not LINE.match(line)]
    return "\n".join([*kept, f"JOBOPS_SECRET_KEY={key}"]) + "\n", True


def main() -> None:
    path = Path(".env")
    try:
        text, new = with_key(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sys.exit("no .env here: copy .env.example to .env first")
    if not new:
        print("JOBOPS_SECRET_KEY is in .env already; it stays as it is")
        return
    path.write_text(text, encoding="utf-8", newline="\n")
    print(
        "A new JOBOPS_SECRET_KEY is in .env. Keep a copy of it in a password manager: without "
        "it, a restored backup cannot check anyone's authenticator."
    )


if __name__ == "__main__":
    main()
