"""Target area (JOB-60): only postings in the places you search are stored.

A posting is kept when **any** of its locations is in the target area, so a role listed
in both Bengaluru and Pune is kept. Everything else is dropped after normalization and
before ``posting`` / ``posting_source``. Raw responses are still stored (R2.2), so a
wider area can be replayed later (``python -m jobops.replay``).

The area is ``JOBOPS_TARGET_LOCATIONS``, a JSON list of location labels as the location
parser writes them (``jobops.postings.location``). Unset, it is the places of the regions in
``JOBOPS_REGIONS``: for India, Bengaluru, Hyderabad and remote within India. City spellings
are canonicalized, so "Bangalore, India" works too. Remote roles open worldwide ("Remote,
Anywhere") or across APAC ("Remote, APAC") are outside the default area; add those labels to
keep them.

    python -m jobops.postings.area show               # the regions and area in use
    python -m jobops.postings.area purge --dry-run    # count stored postings outside it
    python -m jobops.postings.area purge              # delete them

``purge`` is for after the area changes. Tracked postings (anything a tracker table
points at, see ``jobops.retention``) are never deleted.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from sqlalchemy import Engine, and_, delete, exists, func, select

from jobops.db.models import Posting, PostingSource
from jobops.postings.location import canonical_city, parse_location, region_of_place
from jobops.postings.schema import NormalizedPosting
from jobops.postings.us_places import COUNTRY as UNITED_STATES
from jobops.regions import REGIONS
from jobops.retention import _tracked  # pyright: ignore[reportPrivateUsage]
from jobops.settings import get_settings

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


def canonical_label(label: str) -> str:
    """``"Bangalore,  India"`` -> ``"Bengaluru, India"``, ``"Austin, TX"`` -> ``"Austin, TX, United
    States"``; other labels only lose extra spaces."""
    text = " ".join(label.split())
    place, sep, rest = text.partition(",")
    city = canonical_city(place)
    if city:
        return f"{city}{sep}{rest}"
    places = parse_location([text]).places
    return places[0].label if len(places) == 1 and places[0].country == UNITED_STATES else text


def target_area(labels: Iterable[str] | None = None) -> frozenset[str]:
    """The area as a set of canonical labels; defaults to the one in the settings."""
    raw = list(labels) if labels is not None else get_settings().target_locations
    area = frozenset(canonical_label(x) for x in raw if x.strip())
    if not area:
        raise ValueError("JOBOPS_TARGET_LOCATIONS is empty, so nothing would be stored")
    return area


def switched_on(locations: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """A profile's locations without those in a region that is switched off."""
    on = {region.name for region in get_settings().regions}
    return [place for place in locations if region_of_place(str(place["city"])) in on]


def own_regions(locations: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    """The regions a profile's locations are in."""
    found = {region_of_place(str(place["city"])) for place in locations}
    return tuple(name for name in REGIONS if name in found)


def in_area(posting: NormalizedPosting, area: frozenset[str]) -> bool:
    return any(label in area for label in posting.locations)


def split_by_area(
    postings: Iterable[NormalizedPosting], area: frozenset[str]
) -> tuple[list[NormalizedPosting], Counter[str]]:
    """Postings in the area, and how many were outside it, per source."""
    kept: list[NormalizedPosting] = []
    outside: Counter[str] = Counter()
    for p in postings:
        if in_area(p, area):
            kept.append(p)
        else:
            outside[p.source] += 1
    return kept, outside


@dataclass(frozen=True)
class PurgeReport:
    area: frozenset[str]
    postings: int  # deleted (or that would be, on a dry run)
    kept_tracked: int  # outside the area but tracked, so kept
    dry_run: bool = False


def purge_outside(
    engine: Engine, area: frozenset[str] | None = None, dry_run: bool = False
) -> PurgeReport:
    """Delete stored postings with no location in the area, in one transaction.

    Jobs added by hand stay: a person chose them, wherever they are.
    """
    area = area or target_area()
    by_hand = exists().where(
        PostingSource.posting_id == Posting.id, PostingSource.source == "manual"
    )
    outside = and_(~Posting.locations.overlap(sorted(area)), ~by_hand)
    with tracer.start_as_current_span("area purge") as span, engine.begin() as conn:
        tracked = _tracked(conn)
        deletable = outside if tracked is None else and_(outside, ~tracked)
        kept = 0
        if tracked is not None:
            kept = conn.scalar(select(func.count()).where(outside, tracked)) or 0
        if dry_run:
            count = conn.scalar(select(func.count()).where(deletable)) or 0
        else:
            count = conn.execute(delete(Posting).where(deletable)).rowcount
        span.set_attribute("jobops.area.postings", count)
        span.set_attribute("jobops.area.kept_tracked", kept)
        span.set_attribute("jobops.area.dry_run", dry_run)
    log.info(
        "area purge%s: %d postings outside %s; %d tracked kept",
        " (dry run)" if dry_run else "",
        count,
        sorted(area),
        kept,
    )
    return PurgeReport(area, count, kept, dry_run)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="python -m jobops.postings.area", description="Target area for stored postings."
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="print the regions and the area in use")
    pr = sub.add_parser("purge", help="delete stored postings outside the area")
    pr.add_argument("--dry-run", action="store_true", help="count only, delete nothing")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    area = target_area()
    if a.cmd == "show":
        print("regions: " + ", ".join(r.name for r in get_settings().regions))
        print("target area: " + "; ".join(sorted(area)))
        return

    from jobops.db import make_engine

    engine = make_engine()
    try:
        r = purge_outside(engine, area, a.dry_run)
    finally:
        engine.dispose()
    verb = "would delete" if r.dry_run else "deleted"
    print(f"target area: {'; '.join(sorted(area))}")
    print(f"{verb} {r.postings} postings outside it")
    if r.kept_tracked:
        print(f"kept {r.kept_tracked} tracked postings outside it")


if __name__ == "__main__":
    main()
