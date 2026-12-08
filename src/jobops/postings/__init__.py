"""Normalized postings: the common schema, parsers and dedupe (M2).

Dedupe (``jobops.postings.dedupe``) touches the database, so it is imported from there.
"""

from jobops.postings.experience import UNKNOWN, ExperienceRange, parse_experience
from jobops.postings.location import (
    UNKNOWN_LOCATION,
    WORK_MODES,
    LocationInfo,
    Place,
    WorkMode,
    parse_location,
)
from jobops.postings.schema import (
    NormalizedPosting,
    clean_html,
    from_source,
    html_to_text,
)

__all__ = [
    "UNKNOWN",
    "UNKNOWN_LOCATION",
    "WORK_MODES",
    "ExperienceRange",
    "LocationInfo",
    "NormalizedPosting",
    "Place",
    "WorkMode",
    "clean_html",
    "from_source",
    "html_to_text",
    "parse_experience",
    "parse_location",
]
