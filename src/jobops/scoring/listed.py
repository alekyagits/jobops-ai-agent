"""Which postings are worth showing and scoring: open and recent (JOB-67).

Companies leave postings open for months, and those crowd out new ones. A posting older
than ``JOBOPS_MAX_POSTING_AGE_DAYS`` is kept and still followed, but it is not listed,
not offered to the agent and not counted in the scoring backlog. Nothing is deleted, so a
higher setting brings it back.

A list has the jobs of one country, or of the countries of the profile when none is asked for
(JOB-110, JOB-130), and only while ``JOBOPS_REGIONS`` has them on (JOB-114). A job added by hand
or from the inbox counts wherever it is. An agent scores only jobs in the countries of the profile.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, exists, false, func, or_, true

from jobops.db.models import PERSONAL_SOURCES, Posting, PostingSource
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


def is_personal() -> ColumnElement[bool]:
    """Added by hand or from someone's inbox (JOB-150): it was chosen, so it counts wherever it
    is."""
    return (
        exists()
        .where(PostingSource.posting_id == Posting.id, PostingSource.source.in_(PERSONAL_SOURCES))
        .correlate(Posting)
    )


def in_region(name: str) -> ColumnElement[bool]:
    """One of the posting's locations is in this region."""
    country = REGIONS[name].country
    place = func.unnest(Posting.locations).column_valued("place")
    return exists().where(or_(place == country, place.endswith(f", {country}"))).correlate(Posting)


def for_regions(names: Collection[str]) -> ColumnElement[bool]:
    """Postings a person in these regions can apply to: one of the locations is there. "Remote,
    Anywhere" alone is not enough, since boards often add it to jobs for one country.

    A region that is switched off gives nothing. With no names at all, there is no limit."""
    if not names:
        return true()
    on = {region.name for region in get_settings().regions}
    return or_(is_personal(), *(in_region(name) for name in names if name in on))


def not_elsewhere(name: str) -> ColumnElement[bool]:
    """For what a person saved, applied to or skipped: all but the jobs that belong in the list
    of another region. One in no region that is on is in every list, so it cannot get lost."""
    others = [region.name for region in get_settings().regions if region.name != name]
    if not others:
        return true()
    return or_(is_personal(), in_region(name), ~or_(*(in_region(other) for other in others)))


def only_switched_off() -> ColumnElement[bool]:
    """Postings in a region that is switched off and in none that is on. Nobody sees them, runs
    do not look for them, and they stay as they are until the region is on again or purged."""
    on = {region.name for region in get_settings().regions}
    off = REGIONS.keys() - on
    if not off:
        return false()
    return and_(
        or_(*(in_region(name) for name in sorted(off))),
        ~or_(*(in_region(name) for name in sorted(on))),
    )
