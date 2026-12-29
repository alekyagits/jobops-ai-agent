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

    python -m jobops.postings.area show               # regions, their postings, the area in use
    python -m jobops.postings.area purge --dry-run    # count stored postings outside it
    python -m jobops.postings.area purge              # delete them

    python -m jobops.postings.area purge --region us --dry-run   # only a switched-off region

``purge`` is for after the area changes. Switching a region off only hides its postings;
``--region`` deletes them, and refuses while the region is on (JOB-114). Tracked postings
(anything a tracker table points at, see ``jobops.retention``) are never deleted.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from sqlalchemy import ColumnElement, Engine, and_, delete, func, select

from jobops.db.models import Posting
from jobops.postings.location import canonical_city, parse_location, region_of_place
from jobops.postings.schema import NormalizedPosting
from jobops.postings.us_places import COUNTRY as UNITED_STATES
from jobops.regions import REGIONS, Region, pick_regions, regions_of
from jobops.retention import _tracked  # pyright: ignore[reportPrivateUsage]
from jobops.scoring.listed import in_region, is_personal, only_switched_off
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


def region_area(name: str) -> frozenset[str]:
    """The part of the target area in one region, which must be switched on."""
    region = _known(name)
    if region not in get_settings().regions:
        raise ValueError(f"{name} is switched off; add it to JOBOPS_REGIONS first")
    area = frozenset(label for label in target_area() if region in regions_of([label]))
    if not area:
        raise ValueError(f"JOBOPS_TARGET_LOCATIONS has no place in {region.country}")
    return area


def _known(name: str) -> Region:
    return pick_regions([name])[0]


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
    kept_tracked: int  # would go too, but something tracks them
    dry_run: bool = False


def purge_outside(
    engine: Engine, area: frozenset[str] | None = None, dry_run: bool = False
) -> PurgeReport:
    """Delete stored postings with no location in the area, in one transaction.

    Jobs added by hand or from the inbox stay: a person chose them, wherever they are.
    """
    area = area or target_area()
    return _purge(engine, ~Posting.locations.overlap(sorted(area)), area, dry_run)


def purge_region(engine: Engine, name: str, dry_run: bool = False) -> PurgeReport:
    """Delete the postings of a switched-off region, as ``purge_outside`` does. One that is also
    in a region that is on stays."""
    if _known(name) in get_settings().regions:
        raise ValueError(f"{name} is switched on; take it out of JOBOPS_REGIONS first")
    return _purge(engine, and_(in_region(name), only_switched_off()), target_area(), dry_run)


def _purge(
    engine: Engine, unwanted: ColumnElement[bool], area: frozenset[str], dry_run: bool
) -> PurgeReport:
    outside = and_(unwanted, ~is_personal())
    with tracer.start_as_current_span("area purge") as span, engine.begin() as conn:
        tracked = _tracked(conn)
        deletable = outside if tracked is None else and_(outside, ~tracked)
        kept = 0
        if tracked is not None:
            kept = (
                conn.scalar(select(func.count()).select_from(Posting).where(outside, tracked)) or 0
            )
        if dry_run:
            count = conn.scalar(select(func.count()).select_from(Posting).where(deletable)) or 0
        else:
            count = conn.execute(delete(Posting).where(deletable)).rowcount
        span.set_attribute("jobops.area.postings", count)
        span.set_attribute("jobops.area.kept_tracked", kept)
        span.set_attribute("jobops.area.dry_run", dry_run)
    log.info(
        "area purge%s: %d postings; the area is %s; %d tracked kept",
        " (dry run)" if dry_run else "",
        count,
        sorted(area),
        kept,
    )
    return PurgeReport(area, count, kept, dry_run)


def region_counts(engine: Engine) -> dict[str, int]:
    """Open postings stored in each region. One in several counts in each."""
    with engine.connect() as conn:
        row = conn.execute(
            select(*(func.count().filter(in_region(name)).label(name) for name in REGIONS))
            .select_from(Posting)
            .where(Posting.status != "closed")
        ).one()
    return dict(zip(REGIONS, row, strict=True))


def _show(engine: Engine) -> None:
    on = {region.name for region in get_settings().regions}
    for name, n in region_counts(engine).items():
        print(f"{name}: {'on' if name in on else 'off'}, {n} open postings stored")
        if name in on:
            print(f"  just switched on? make replay REGION={name}")
        elif n:
            print(f"  hidden, not deleted. What a purge would delete: make purge REGION={name}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="python -m jobops.postings.area", description="Target area for stored postings."
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="print the regions and the area in use")
    pr = sub.add_parser("purge", help="delete stored postings outside the area")
    pr.add_argument("--region", help="only the postings of this switched-off region")
    pr.add_argument("--dry-run", action="store_true", help="count only, delete nothing")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    from jobops.db import make_engine

    area = target_area()
    print(f"target area: {'; '.join(sorted(area))}")
    engine = make_engine()
    try:
        if a.cmd == "show":
            _show(engine)
            return
        if a.region is not None:  # an empty name is a mistake, not "everything"
            r = purge_region(engine, a.region, a.dry_run)
        else:
            r = purge_outside(engine, area, a.dry_run)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        engine.dispose()
    verb = "would delete" if r.dry_run else "deleted"
    where = f"only in {a.region}" if a.region else "outside it"
    print(f"{verb} {r.postings} postings {where}")
    if r.kept_tracked:
        print(f"kept {r.kept_tracked} tracked postings {where}")


if __name__ == "__main__":
    main()
