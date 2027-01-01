"""Closing postings that are gone (R3.3, R3.4, JOB-33).

After a run has stored what it found (``jobops.postings.dedupe``), ``close_missing``:

1. adds a miss to every listing whose source **answered in full for its company** this
   run but did not include it. A company whose fetch failed is not "checked", so its
   listings get no miss: a timeout or a 403 never closes anything. A board of many
   companies names the listings that are gone instead (JOB-165);
2. closes postings whose listings have **all** been missed 2 runs in a row (a job still
   live on another source stays open), and postings left with no listing at all (a
   renamed job moved to a new posting);
3. closes postings of companies switched off in the watchlist, since nobody checks them
   any more.

A job added by hand or from the board-check inbox (``jobops.inbox``) has no board to check, so
it is left open, also when its company is switched off. Once a board lists it too, only
the board's listings decide.

A posting only in regions that are switched off gets no miss: the board may list it, but the
run does not keep it. Without this it would be closed, and later deleted, by a mere switch
(JOB-114).

Seeing a listing again resets its misses (in the upsert), and a closed posting that
comes back is labelled ``reposted``.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping

from sqlalchemy import Engine, and_, exists, func, or_, select, update
from sqlalchemy.orm import Session

from jobops.db.models import PERSONAL_SOURCES, Company, Posting, PostingSource
from jobops.scoring.listed import only_switched_off

log = logging.getLogger(__name__)

#: Consecutive checked runs without a listing before it counts as gone (R3.4).
MISSES_TO_CLOSE = 2


def close_missing(
    engine: Engine,
    run_id: int,
    checked: Mapping[str, Iterable[str]],
    gone: Mapping[str, Iterable[str]] | None = None,
) -> Counter[str]:
    """Count misses for this run and close what is gone. Returns closed postings per
    source they were listed on. ``checked`` maps source -> company names it answered for,
    and ``gone`` source -> external ids it said are not open any more.
    """
    pairs = [
        and_(PostingSource.source == source, Posting.company_name.in_(sorted(set(names))))
        for source, names in checked.items()
        if names
    ]
    pairs += [
        and_(PostingSource.source == source, PostingSource.external_id.in_(sorted(ids)))
        for source, ids in (gone or {}).items()
        if ids
    ]
    with Session(engine) as s:
        if pairs:
            missed = (
                update(PostingSource)
                .where(
                    PostingSource.posting_id == Posting.id,
                    PostingSource.last_run_id.is_distinct_from(run_id),
                    or_(*pairs),
                    ~only_switched_off(),
                )
                .values(missed_runs=PostingSource.missed_runs + 1)
            )
            s.execute(missed)

        listing = exists().where(PostingSource.posting_id == Posting.id)
        on_a_board = listing.where(PostingSource.source.not_in(PERSONAL_SOURCES))
        still_listed = on_a_board.where(PostingSource.missed_runs < MISSES_TO_CLOSE)
        only_personal = listing & ~on_a_board
        switched_off = Posting.company_id.in_(
            select(Company.id).where(Company.watchlist.is_(False))
        )
        closed_ids = list(
            s.scalars(
                update(Posting)
                .where(
                    Posting.status != "closed",
                    ~only_personal,
                    or_(~still_listed, switched_off),
                )
                .values(status="closed", closed_at=func.now())
                .returning(Posting.id)
            )
        )
        by_source: Counter[str] = Counter()
        if closed_ids:
            rows = s.execute(
                select(PostingSource.source, func.count(PostingSource.posting_id.distinct()))
                .where(PostingSource.posting_id.in_(closed_ids))
                .group_by(PostingSource.source)
            )
            by_source.update({source: count for source, count in rows})
        s.commit()
    log.info("run %d: closed %d postings", run_id, len(closed_ids), extra={"run_id": run_id})
    return by_source
