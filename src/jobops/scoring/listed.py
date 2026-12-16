"""Which postings are worth showing and scoring: open and recent (JOB-67).

Companies leave postings open for months, and those crowd out new ones. A posting older
than ``JOBOPS_MAX_POSTING_AGE_DAYS`` is kept and still followed, but it is not listed,
not offered to the agent and not counted in the scoring backlog. Nothing is deleted, so a
higher setting brings it back.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, func

from jobops.db.models import Posting
from jobops.settings import get_settings


def posted() -> ColumnElement[datetime]:
    """When a posting went up, or when we first saw it if the source gives no date."""
    return func.coalesce(Posting.posted_at, Posting.first_seen_at)


def max_age_days() -> int:
    return get_settings().jobops_max_posting_age_days


def is_listed(now: datetime) -> ColumnElement[bool]:
    """Open, and not older than the setting allows."""
    return and_(Posting.status != "closed", posted() >= now - timedelta(days=max_age_days()))
