"""Reject commit messages that carry AI attribution.

Every commit in this repo is authored by its human owner. This check blocks
``Co-Authored-By:`` trailers that name an AI tool and "Generated with/by <AI tool>"
lines.

Usage:
    check_commit_msg.py MSG_FILE          # commit-msg hook (pre-commit passes the file)
    check_commit_msg.py --range A..B      # CI: check every commit in a git range
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

AI_NAMES = r"(?:claude|anthropic|kiro|copilot|openai|chatgpt|gpt-?\d*|gemini|cursor|codeium|ai)"

PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"^\s*co-authored-by:.*\b{AI_NAMES}\b", re.IGNORECASE),
    # Only at the start of a line (after an optional emoji), the way tools append it.
    re.compile(rf"^\W*generated\s+(?:with|by)\b.*\b{AI_NAMES}\b", re.IGNORECASE),
)

SCISSORS = "# ------------------------ >8 ------------------------"


def find_violations(message: str) -> list[str]:
    """Return the lines of ``message`` that carry AI attribution."""
    bad: list[str] = []
    for line in message.splitlines():
        if line.startswith(SCISSORS):
            break  # everything below is the diff shown by `git commit -v`
        if line.startswith("#"):
            continue  # git strips comment lines
        if any(p.search(line) for p in PATTERNS):
            bad.append(line.strip())
    return bad


def _messages_in_range(rev_range: str) -> list[tuple[str, str]]:
    out = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "log", "--format=%H%x00%B%x01", rev_range],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    commits: list[tuple[str, str]] = []
    for chunk in out.split("\x01"):
        chunk = chunk.strip("\n")
        if chunk:
            sha, _, body = chunk.partition("\x00")
            commits.append((sha[:12], body))
    return commits


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reject commit messages with AI attribution.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("msg_file", nargs="?", type=Path, help="commit message file")
    group.add_argument("--range", dest="rev_range", help="git revision range, e.g. A..B")
    args = parser.parse_args(argv)

    if args.rev_range:
        targets = _messages_in_range(args.rev_range)
    else:
        targets = [("commit message", args.msg_file.read_text(encoding="utf-8"))]

    failed = False
    for name, message in targets:
        for line in find_violations(message):
            failed = True
            print(f"{name}: AI attribution is not allowed: {line!r}", file=sys.stderr)

    if failed:
        print(
            "\nCommits in this repo are authored by you alone. Remove the line(s) above "
            "(git commit --amend, or git rebase -i for older commits).",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
