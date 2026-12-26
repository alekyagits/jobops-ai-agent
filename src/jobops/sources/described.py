"""Career sites whose job list has no descriptions: one more request per job (JOB-133).

The description of a job is read once. Later runs take it from the database, so a run costs
the pages of the list and the jobs that are new. An edit of a description is not noticed.
Only jobs in the target area are read, the newest first, and at most ``descriptions_per_run``
of them; the others follow in the next runs.
"""

from __future__ import annotations

import logging
from abc import abstractmethod
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobops.db.models import Posting, PostingSource
from jobops.sources.base import CompanyTarget, SourceAdapter, SourcePosting
from jobops.sources.http import FetchError, PoliteClient

if TYPE_CHECKING:
    from sqlalchemy import Engine

log = logging.getLogger(__name__)
LONG_AGO = datetime.min.replace(tzinfo=UTC)


class DescribedAdapter(SourceAdapter):
    """Base of the adapters that read each description on its own."""

    descriptions_per_run: ClassVar[int] = 150

    def __init__(self) -> None:
        self.stored: dict[str, str] = {}

    def targets(self, engine: Engine) -> list[CompanyTarget]:
        query = (
            select(PostingSource.external_id, Posting.description_html)
            .join(Posting, Posting.id == PostingSource.posting_id)
            .where(PostingSource.source == self.name, Posting.description_html.is_not(None))
        )
        with Session(engine) as s:
            self.stored = {external_id: text for external_id, text in s.execute(query) if text}
        return super().targets(engine)

    def replays(self, url: str) -> bool:
        """A stored list alone would make jobs without a description; the next run reads all."""
        return False

    @abstractmethod
    async def description(
        self, client: PoliteClient, company: CompanyTarget, posting: SourcePosting
    ) -> str | None:
        """Read the description of one job, as HTML."""

    async def described(
        self, client: PoliteClient, company: CompanyTarget, postings: list[SourcePosting]
    ) -> list[SourcePosting]:
        """The same postings, with the descriptions we have or could read now."""
        from jobops.postings import from_source  # local: postings imports sources
        from jobops.postings.area import in_area, target_area

        area = target_area()
        found = {p.external_id: self.stored.get(p.external_id) for p in postings}
        new = [p for p in postings if not found[p.external_id] and in_area(from_source(p), area)]
        new.sort(key=lambda p: p.posted_at or LONG_AGO, reverse=True)
        for posting in new[: self.descriptions_per_run]:
            try:
                found[posting.external_id] = await self.description(client, company, posting)
            except FetchError as exc:
                if exc.status_code == 404:  # closed since the list was read
                    continue
                log.warning("%s %s: descriptions stop here: %s", self.name, company.name, exc)
                break
        return [replace(p, description_html=found[p.external_id]) for p in postings]


def split_slug(company: CompanyTarget) -> tuple[str, str]:
    """``host/name`` of the watchlist."""
    host, _, name = company.board_slug.partition("/")
    if not host or not name:
        raise ValueError(f"{company.name}: board_slug must be host/name")
    return host, name


def broken_fields(exc: ValidationError) -> str:
    """Which fields broke and how often, without the posting content."""
    broken: dict[str, int] = {}
    for error in exc.errors(include_input=False, include_url=False):
        path = ".".join(str(p) for p in error["loc"] if isinstance(p, str)) or "job list"
        key = f"{path}: {error['msg']}"
        broken[key] = broken.get(key, 0) + 1
    return "; ".join(f"{key} (x{n})" for key, n in list(broken.items())[:5])
