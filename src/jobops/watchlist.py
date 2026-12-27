"""Watchlist YAML: load, validate and sync into the ``company`` table (JOB-27).

The YAML file is the source of truth for which companies we collect from. Syncing:

- adds companies that are new in the file,
- updates ATS, board slug, careers URL and enabled flag when they change,
- sets ``watchlist = false`` for companies no longer in the file. Rows are never
  deleted, so stored raw responses keep their company link.

Run it with ``python -m jobops.watchlist sync`` (or ``make watchlist``).
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import Engine, func, or_, select
from sqlalchemy.orm import Session

from jobops.db.models import Company
from jobops.regions import pick_regions
from jobops.settings import get_settings
from jobops.sources.base import CompanyTarget

log = logging.getLogger(__name__)

Ats = Literal[
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "keka",
    "eightfold",
    "oracle",
    "sitemap",
]

PUBLIC_BOARD_URL: dict[str, str] = {
    "greenhouse": "https://job-boards.greenhouse.io/{slug}",
    "lever": "https://jobs.lever.co/{slug}",
    "ashby": "https://jobs.ashbyhq.com/{slug}",
    "smartrecruiters": "https://jobs.smartrecruiters.com/{slug}",
    "workable": "https://apply.workable.com/{slug}/",
    "keka": "https://{slug}.keka.com/careers/",
    # Their board_slug is host/name (jobops.sources.described)
    "eightfold": "https://{host}/careers",
    "oracle": "https://{host}/hcmUI/CandidateExperience/en/sites/{part}/jobs",
    # host/path of the sitemap (jobops.sources.sitemap)
    "sitemap": "https://{host}/",
}


class WatchlistError(ValueError):
    """The watchlist file is malformed; the message says where."""


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=200)
    board_slug: str = Field(
        min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$"
    )
    enabled: bool = True
    careers_url: str | None = None
    #: Fetch it only when one of these is in JOBOPS_REGIONS; empty: always (JOB-111)
    regions: tuple[str, ...] = ()
    note: str | None = None
    ats: Ats = "greenhouse"  # set from the YAML group, not written per entry

    @field_validator("regions")
    @classmethod
    def _known_regions(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(region.name for region in pick_regions(names)) if names else ()

    @model_validator(mode="after")
    def _slug_fits(self) -> Entry:
        slashes = self.board_slug.count("/")
        if self.ats == "sitemap":
            if not slashes:
                raise ValueError("board_slug is host/path for sitemap")
        elif slashes != (self.ats in ("eightfold", "oracle")):
            raise ValueError("board_slug is host/name for eightfold and oracle, else one name")
        return self

    @property
    def url(self) -> str:
        host, _, part = self.board_slug.partition("/")
        address = PUBLIC_BOARD_URL[self.ats].format(slug=self.board_slug, host=host, part=part)
        return self.careers_url or address


def default_path() -> Path:
    return Path(str(resources.files("jobops") / "data" / "watchlist.yaml"))


def parse(text: str) -> list[Entry]:
    """Parse watchlist YAML (groups keyed by ATS) into validated entries."""
    data: Any = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise WatchlistError("top level must map ATS names to lists of companies")
    entries: list[Entry] = []
    allowed = set(PUBLIC_BOARD_URL)
    for ats, items in data.items():  # pyright: ignore[reportUnknownVariableType]
        if ats not in allowed:
            raise WatchlistError(f"unknown ATS group {ats!r}; use one of {sorted(allowed)}")
        if not isinstance(items, list):
            raise WatchlistError(f"{ats}: expected a list of companies")
        for i, item in enumerate(items):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            if not isinstance(item, dict):
                raise WatchlistError(f"{ats}[{i}]: expected a mapping")
            try:
                entries.append(Entry.model_validate({**item, "ats": ats}))
            except ValidationError as exc:
                raise WatchlistError(f"{ats}[{i}]: {exc}") from exc
    _check_unique(entries)
    return entries


def load(path: Path | None = None) -> list[Entry]:
    return parse((path or default_path()).read_text(encoding="utf-8"))


def _check_unique(entries: Sequence[Entry]) -> None:
    names: set[str] = set()
    boards: set[tuple[str, str]] = set()
    for e in entries:
        if e.name.casefold() in names:
            raise WatchlistError(f"duplicate company name {e.name!r}")
        if (e.ats, e.board_slug.casefold()) in boards:
            raise WatchlistError(f"duplicate board {e.ats}/{e.board_slug}")
        names.add(e.name.casefold())
        boards.add((e.ats, e.board_slug.casefold()))


@dataclass
class SyncReport:
    added: list[str] = field(default_factory=list[str])
    updated: list[str] = field(default_factory=list[str])
    removed: list[str] = field(default_factory=list[str])
    unchanged: int = 0

    def __str__(self) -> str:
        return (
            f"added {len(self.added)}, updated {len(self.updated)}, "
            f"removed from watchlist {len(self.removed)}, unchanged {self.unchanged}"
        )


def sync(engine: Engine, entries: Sequence[Entry]) -> SyncReport:
    """Make the company table match the watchlist, in one transaction."""
    report = SyncReport()
    wanted = {e.name: e for e in entries}
    with Session(engine) as s:
        existing = {c.name: c for c in s.scalars(select(Company))}
        for name, e in wanted.items():
            row = existing.get(name)
            values = {
                "ats": e.ats,
                "board_slug": e.board_slug,
                "careers_url": e.url,
                "watchlist": e.enabled,
                "regions": list(e.regions),
            }
            if row is None:
                s.add(Company(name=name, **values))
                report.added.append(name)
            elif any(getattr(row, k) != v for k, v in values.items()):
                for k, v in values.items():
                    setattr(row, k, v)
                report.updated.append(name)
            else:
                report.unchanged += 1
        for name, row in existing.items():
            if name not in wanted and row.watchlist:
                row.watchlist = False
                report.removed.append(name)
        s.commit()
    return report


def targets(engine: Engine, ats: str) -> list[CompanyTarget]:
    """Enabled watchlist companies for one ATS, as adapter input, ordered by name. Those of
    regions that are switched off are left out."""
    on = [region.name for region in get_settings().regions]
    query = (
        select(Company)
        .where(Company.ats == ats, Company.watchlist.is_(True), Company.board_slug.is_not(None))
        .where(or_(func.cardinality(Company.regions) == 0, Company.regions.overlap(on)))
        .order_by(Company.name)
    )
    with Session(engine) as s:
        return [
            CompanyTarget(
                name=c.name,
                board_slug=c.board_slug or "",
                company_id=c.id,
                regions=tuple(c.regions),
            )
            for c in s.scalars(query)
        ]


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.watchlist", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd in ("sync", "check"):
        sp = sub.add_parser(cmd)
        sp.add_argument("--file", type=Path, help="watchlist YAML (default: packaged file)")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    path = a.file or default_path()
    try:
        entries = load(path)
    except (WatchlistError, yaml.YAMLError, OSError) as exc:
        raise SystemExit(f"{path}: INVALID\n  - {exc}") from exc
    enabled = sum(e.enabled for e in entries)
    log.info("watchlist: %d companies, %d enabled", len(entries), enabled)
    if a.cmd == "sync":
        from jobops.db import make_engine

        engine = make_engine()
        try:
            log.info("sync: %s", sync(engine, entries))
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
