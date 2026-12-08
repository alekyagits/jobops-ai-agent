"""Normalized postings: the common schema and, later, parsing and dedupe (M2)."""

from jobops.postings.experience import UNKNOWN, ExperienceRange, parse_experience
from jobops.postings.schema import (
    WORK_MODES,
    NormalizedPosting,
    WorkMode,
    clean_html,
    from_source,
    html_to_text,
)

__all__ = [
    "UNKNOWN",
    "WORK_MODES",
    "ExperienceRange",
    "NormalizedPosting",
    "WorkMode",
    "clean_html",
    "from_source",
    "html_to_text",
    "parse_experience",
]
