"""Fail when a change to the app comes without a change to the docs (JOB-167).

Applies to what people use or run: the package, the compose files, the Makefile, the image,
the scripts and ``.env.example``. Tests and CI files do not count. Any ``.md`` file passes;
whether it is the right one is for the review, and ``tests/test_docs.py`` checks what it names.

A change that needs no docs says so, with the reason, on a line of a commit message:

    Docs: none, the page looks the same

Usage:
    check_docs.py --range A...B      # CI: everything a pull request changes
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence

APP = re.compile(
    r"^(?:src/|scripts/(?!ci/|check_)|grafana/"
    r"|Dockerfile$|Makefile$|\.env\.example$|compose[^/]*\.yaml$)"
)
NOT_NEEDED = re.compile(r"^docs:[ \t]*none\b[ \t,:.-]*\w", re.IGNORECASE | re.MULTILINE)


def undocumented(files: Iterable[str], messages: str) -> list[str]:
    """The changed files of the app, when neither a doc nor a reason comes with them."""
    names = list(files)
    if any(name.endswith(".md") for name in names) or NOT_NEEDED.search(messages):
        return []
    return [name for name in names if APP.match(name)]


def git(*args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed program, no shell
        ["git", *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail when an app change has no docs.")
    parser.add_argument("--range", dest="rev_range", required=True, help="such as A...B")
    rev_range: str = parser.parse_args(argv).rev_range

    files = git("diff", "--name-only", rev_range).splitlines()
    messages = git("log", "--format=%B", rev_range.replace("...", ".."))
    missing = undocumented(files, messages)
    if not missing:
        return 0
    print("The app changed, but no .md file did:", file=sys.stderr)
    for name in missing:
        print(f"  {name}", file=sys.stderr)
    print(
        "\nUpdate what the docs say about it (CONTRIBUTING.md, Docs). If nothing needs it, add a "
        "line to a commit message:\n  Docs: none, <reason>",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
