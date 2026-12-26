"""Which postings are worth showing and scoring: open and recent (JOB-67).

Companies leave postings open for months, and those crowd out new ones. A posting older
than ``JOBOPS_MAX_POSTING_AGE_DAYS`` is kept and still followed, but it is not listed,
not offered to the agent and not counted in the scoring backlog. Nothing is deleted, so a
higher setting brings it back.

A person also sees only jobs in the countries of their profile (JOB-110), and those open to the
whole world. A job they added by hand counts wherever it is.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, exists, func, or_, true

from jobops.db.models import Posting, PostingSource
from jobops.regions import REGIONS
from jobops.settings import get_settings


def posted() -> ColumnElement[datetime]:
    """When a posting went up, or when we first saw it if the source gives no date."""
    return func.coalesce(Posting.posted_at, Posting.first_seen_at)


def max_age_days() -> int:
    return get_settings().jobops_max_posting_age_days


def is_listed(now: datetime) -> ColumnElement[bool]:
    """Open, and not older than the setting allows."""
    return and_(Posting.status != "closed", posted() >= now - timedelta(days=max_age_days()))


def is_manual() -> ColumnElement[bool]:
    """For a query on ``Posting``: added by hand, whether or not a board lists it too."""
    return (
        exists()
        .where(PostingSource.posting_id == Posting.id, PostingSource.source == "manual")
        .correlate(Posting)
    )


def in_region(name: str) -> ColumnElement[bool]:
    """One of the posting's locations is in this region."""
    country = REGIONS[name].country
    place = func.unnest(Posting.locations).column_valued("place")
    return exists().where(or_(place == country, place.endswith(f", {country}"))).correlate(Posting)


def for_regions(names: Collection[str]) -> ColumnElement[bool]:
    """All but the postings that are only in other regions. A place in no region we know, such
    as "Remote, Anywhere", does not hide a posting."""
    others = [in_region(name) for name in REGIONS if name not in names]
    if not names or not others:
        return true()
    return or_(
        ~or_(*others),
        *(in_region(name) for name in names),
        Posting.locations.contains(["Remote, Anywhere"]),
        is_manual(),
    )
