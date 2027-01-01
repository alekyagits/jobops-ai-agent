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
from jobops.sources.eightfold import EightfoldAdapter
from jobops.sources.greenhouse import GreenhouseAdapter
from jobops.sources.http import FetchError, PoliteClient, RobotsDisallowed
from jobops.sources.keka import KekaAdapter
from jobops.sources.lever import LeverAdapter
from jobops.sources.oracle import OracleAdapter
from jobops.sources.remote_boards import HimalayasAdapter, WeWorkRemotelyAdapter
from jobops.sources.sitemap import SitemapAdapter
from jobops.sources.workable import WorkableAdapter

#: Every adapter, keyed by source name (= the ATS in the watchlist for board sources).
#: A run with no sources named takes those whose ``enabled()`` is true.
ADAPTERS: dict[str, type[SourceAdapter]] = {
    GreenhouseAdapter.name: GreenhouseAdapter,
    LeverAdapter.name: LeverAdapter,
    AshbyAdapter.name: AshbyAdapter,
    KekaAdapter.name: KekaAdapter,
    WorkableAdapter.name: WorkableAdapter,
    EightfoldAdapter.name: EightfoldAdapter,
    OracleAdapter.name: OracleAdapter,
    SitemapAdapter.name: SitemapAdapter,
    AdzunaAdapter.name: AdzunaAdapter,
    HimalayasAdapter.name: HimalayasAdapter,
    WeWorkRemotelyAdapter.name: WeWorkRemotelyAdapter,
}

__all__ = [
    "ADAPTERS",
    "AdzunaAdapter",
    "AshbyAdapter",
    "CompanyTarget",
    "ContractError",
    "EightfoldAdapter",
    "FetchError",
    "GreenhouseAdapter",
    "HimalayasAdapter",
    "KekaAdapter",
    "LeverAdapter",
    "OracleAdapter",
    "PoliteClient",
    "RobotsDisallowed",
    "RunReport",
    "SitemapAdapter",
    "SourceAdapter",
    "SourcePosting",
    "SourceResult",
    "WeWorkRemotelyAdapter",
    "WorkableAdapter",
    "collect_all",
    "collect_source",
]
