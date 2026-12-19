"""Job source adapters and the polite HTTP client they share."""

from jobops.sources.adzuna import AdzunaAdapter
from jobops.sources.ashby import AshbyAdapter
from jobops.sources.base import (
    CompanyTarget,
    ContractError,
    RunReport,
    SourceAdapter,
    SourcePosting,
    SourceResult,
    collect_all,
    collect_source,
)
from jobops.sources.greenhouse import GreenhouseAdapter
from jobops.sources.http import FetchError, PoliteClient, RobotsDisallowed
from jobops.sources.keka import KekaAdapter
from jobops.sources.lever import LeverAdapter
from jobops.sources.workable import WorkableAdapter

#: Every adapter, keyed by source name (= the ATS in the watchlist for board sources).
#: A run with no sources named takes those whose ``enabled()`` is true.
ADAPTERS: dict[str, type[SourceAdapter]] = {
    GreenhouseAdapter.name: GreenhouseAdapter,
    LeverAdapter.name: LeverAdapter,
    AshbyAdapter.name: AshbyAdapter,
    KekaAdapter.name: KekaAdapter,
    WorkableAdapter.name: WorkableAdapter,
    AdzunaAdapter.name: AdzunaAdapter,
}

__all__ = [
    "ADAPTERS",
    "AdzunaAdapter",
    "AshbyAdapter",
    "CompanyTarget",
    "ContractError",
    "FetchError",
    "GreenhouseAdapter",
    "KekaAdapter",
    "LeverAdapter",
    "PoliteClient",
    "RobotsDisallowed",
    "RunReport",
    "SourceAdapter",
    "SourcePosting",
    "SourceResult",
    "WorkableAdapter",
    "collect_all",
    "collect_source",
]
