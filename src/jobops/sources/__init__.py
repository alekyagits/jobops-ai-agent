"""Job source adapters and the polite HTTP client they share."""

from jobops.sources.ashby import AshbyAdapter
from jobops.sources.base import (
    CompanyTarget,
    RunReport,
    SourceAdapter,
    SourcePosting,
    SourceResult,
    collect_all,
    collect_source,
)
from jobops.sources.greenhouse import GreenhouseAdapter
from jobops.sources.http import FetchError, PoliteClient, RobotsDisallowed
from jobops.sources.lever import LeverAdapter

#: Every adapter the pipeline runs, keyed by source name (= the ATS in the watchlist).
ADAPTERS: dict[str, type[SourceAdapter]] = {
    GreenhouseAdapter.name: GreenhouseAdapter,
    LeverAdapter.name: LeverAdapter,
    AshbyAdapter.name: AshbyAdapter,
}

__all__ = [
    "ADAPTERS",
    "AshbyAdapter",
    "CompanyTarget",
    "FetchError",
    "GreenhouseAdapter",
    "LeverAdapter",
    "PoliteClient",
    "RobotsDisallowed",
    "RunReport",
    "SourceAdapter",
    "SourcePosting",
    "SourceResult",
    "collect_all",
    "collect_source",
]
