"""Job source adapters and the polite HTTP client they share."""

from jobops.sources.base import (
    CompanyTarget,
    RunReport,
    SourceAdapter,
    SourcePosting,
    SourceResult,
    collect_all,
    collect_source,
)
from jobops.sources.http import FetchError, PoliteClient, RobotsDisallowed

__all__ = [
    "CompanyTarget",
    "FetchError",
    "PoliteClient",
    "RobotsDisallowed",
    "RunReport",
    "SourceAdapter",
    "SourcePosting",
    "SourceResult",
    "collect_all",
    "collect_source",
]
