"""What a new user tells JobOps before they have a profile (JOB-103).

1. The country to search in, the places there and how they want to work. Only the countries of
   ``JOBOPS_REGIONS`` can be picked, and only places whose jobs this installation keeps.
2. One resume. Its text is kept, not the file.

Both are drafts. ``jobops.details`` makes the profile, once the person checked what was read
(JOB-126). Everything here goes through the engine of one person, so it can only be about
that person.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import Onboarding
from jobops.postings.area import canonical_label
from jobops.regions import Region
from jobops.settings import get_settings

WORK_MODES = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}


class ChoiceError(ValueError):
    """What the person picked does not go together; the text says why."""


@dataclass(frozen=True)
class Choice:
    """One country and its places to pick from."""

    region: Region
    places: tuple[str, ...]


def choices() -> list[Choice]:
    """The countries that are switched on, with the places whose jobs are kept."""
    settings = get_settings()
    labels = [canonical_label(label) for label in settings.target_locations]
    found: list[Choice] = []
    for region in settings.regions:
        ending = f", {region.country}"
        places = [
            label.removesuffix(ending)
            for label in labels
            if label == region.country or (label.endswith(ending) and label != region.remote)
        ]
        found.append(Choice(region, tuple(dict.fromkeys(places))))
    return found


def locations(region: str, places: Iterable[str], modes: Iterable[str]) -> list[dict[str, Any]]:
    """The places as a profile writes them: each with its work modes. Remote work counts for
    the whole country."""
    choice = next((c for c in choices() if c.region.name == region), None)
    if choice is None:
        raise ChoiceError("Pick a country.")
    picked = set(places)
    wanted = [mode for mode in WORK_MODES if mode in set(modes)]
    if not wanted:
        raise ChoiceError("Pick at least one way to work.")
    cities = [place for place in choice.places if place in picked]
    if not cities and wanted != ["remote"]:
        raise ChoiceError("Pick at least one place, or only remote work.")
    found: list[dict[str, Any]] = [{"city": city, "work_modes": wanted} for city in cities]
    if "remote" in wanted and choice.region.country not in cities:
        found.append({"city": choice.region.country, "work_modes": ["remote"]})
    return found


def find(engine: Engine) -> Onboarding | None:
    """This person's answers so far. A country that was switched off since does not count."""
    with Session(engine, expire_on_commit=False) as s:
        row = s.scalars(select(Onboarding)).one_or_none()
    on = {choice.region.name for choice in choices()}
    return row if row is not None and row.region in on else None


def save_places(
    engine: Engine, user_id: int, region: str, found: list[dict[str, Any]], now: datetime
) -> None:
    """Keep the country and places; a resume uploaded before stays."""
    values = {"region": region, "locations": found, "updated_at": now}
    with Session(engine) as s:
        s.execute(
            insert(Onboarding)
            .values(user_id=user_id, **values)
            .on_conflict_do_update(index_elements=[Onboarding.user_id], set_=values)
        )
        s.commit()


def save_resume(engine: Engine, saved: Onboarding, text: str, now: datetime) -> None:
    """Keep the text in place of an earlier one, beside the places of ``saved``; the details are
    read from it again."""
    values = {"resume_text": text, "draft": None, "updated_at": now}
    with Session(engine) as s:
        s.execute(
            insert(Onboarding)
            .values(user_id=saved.user_id, region=saved.region, locations=saved.locations, **values)
            .on_conflict_do_update(index_elements=[Onboarding.user_id], set_=values)
        )
        s.commit()


def forget(engine: Engine, user_id: int) -> None:
    """Delete the answers and the resume's text."""
    with Session(engine) as s:
        s.execute(delete(Onboarding).where(Onboarding.user_id == user_id))
        s.commit()
