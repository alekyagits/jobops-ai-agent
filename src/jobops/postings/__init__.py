"""Normalized postings: the common schema and, later, parsing and dedupe (M2)."""

from jobops.postings.schema import (
    WORK_MODES,
    NormalizedPosting,
    WorkMode,
    clean_html,
    from_source,
    html_to_text,
)

__all__ = [
    "WORK_MODES",
    "NormalizedPosting",
    "WorkMode",
    "clean_html",
    "from_source",
    "html_to_text",
]
