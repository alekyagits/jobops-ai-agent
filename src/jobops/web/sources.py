"""What the pages call the source of a job (JOB-157)."""

from __future__ import annotations

from collections.abc import Iterable

#: Sources whose own name does not say where a job is from. The inbox is filled by a board check.
SOURCE_NAMES = {
    "inbox": "Inbox",
    "manual": "Added by you",
    "sitemap": "Company site",
    "weworkremotely": "We Work Remotely",
}


def source_text(sources: Iterable[str]) -> str:
    """Where JobOps found a job, such as "Greenhouse, Inbox"."""
    return ", ".join(sorted(SOURCE_NAMES.get(name, name.capitalize()) for name in sources))
