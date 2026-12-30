"""One posting with its full score for a profile: the job card (R5.3, R6.2, JOB-46).

Shows the agent score when there is one, else the pre-score, like the job list. Closed
and old postings still have a card, so a bookmark keeps working.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from jobops.db.models import AgentScore, Application, Posting, PostingSource, Prescore, Profile
from jobops.decisions import is_skipped
from jobops.scoring.ranking import RankedJob
from jobops.scoring.rules import DIMENSIONS

#: Years above the person's own that are still "a bit more".
A_BIT_MORE = 2


@dataclass(frozen=True)
class Part:
    """One dimension of the score."""

    name: str
    points: float
    weight: int  # the most points it can give
    rating: int  # 0-100
    note: str


@dataclass(frozen=True)
class Listing:
    source: str
    url: str
    last_seen_at: datetime


@dataclass(frozen=True)
class JobCard:
    job: RankedJob
    prescore: float
    parts: tuple[Part, ...]
    why: str | None  # only an agent writes one
    model: str | None
    scored_at: datetime
    matched_skills: tuple[str, ...]
    missing_skills: tuple[str, ...]
    listings: tuple[Listing, ...]
    description: str


def job_card(engine: Engine, profile_id: int, posting_id: int) -> JobCard | None:
    """The card, or None when the posting does not exist or has no score for the profile."""
    with Session(engine) as s:
        row = s.execute(
            select(Posting, Prescore, Profile.weights, is_skipped(profile_id))
            .join(Prescore, Prescore.posting_id == Posting.id)
            .join(Profile, Profile.id == Prescore.profile_id)
            .where(Posting.id == posting_id, Prescore.profile_id == profile_id)
        ).one_or_none()
        if row is None:
            return None
        posting, pre, weights, skipped = row
        agent = s.scalar(
            select(AgentScore).where(
                AgentScore.posting_id == posting_id, AgentScore.profile_id == profile_id
            )
        )
        tracked = s.scalar(
            select(Application).where(
                Application.posting_id == posting_id, Application.profile_id == profile_id
            )
        )
        score = agent or pre
        sources = s.scalars(
            select(PostingSource)
            .where(PostingSource.posting_id == posting_id)
            .order_by(PostingSource.last_seen_at.desc(), PostingSource.id)
        )
        listings = {
            (src.source, src.url): Listing(src.source, src.url, src.last_seen_at) for src in sources
        }
        return JobCard(
            job=RankedJob(
                posting_id=posting.id,
                title=posting.title,
                company=posting.company_name,
                locations=tuple(posting.locations),
                work_mode=posting.work_mode,
                experience_min=posting.experience_min,
                experience_max=posting.experience_max,
                apply_url=posting.apply_url,
                posted_at=posting.posted_at or posting.first_seen_at,
                score=score.total,
                by_agent=agent is not None,
                closed=posting.status == "closed",
                sources=tuple(sorted({li.source for li in listings.values()})),
                decision="skipped" if skipped else tracked.state if tracked else None,
                decided_at=tracked.changed_at if tracked else None,
            ),
            prescore=pre.total,
            parts=tuple(_part(d, score, weights.get(d, 0)) for d in DIMENSIONS),
            why=agent.why if agent else None,
            model=agent.model if agent else None,
            scored_at=score.scored_at,
            matched_skills=tuple(score.matched_skills),
            missing_skills=tuple(score.missing_skills),
            listings=tuple(listings.values()),
            description=posting.description_text or "",
        )


def score_parts(
    engine: Engine, profile_id: int, posting_ids: Sequence[int]
) -> dict[int, tuple[Part, ...]]:
    """The parts of each job's score, as on its card, for a whole list at once."""
    with Session(engine) as s:
        rows = s.execute(
            select(Prescore, AgentScore, Profile.weights)
            .join(Profile, Profile.id == Prescore.profile_id)
            .outerjoin(
                AgentScore,
                (AgentScore.posting_id == Prescore.posting_id)
                & (AgentScore.profile_id == Prescore.profile_id),
            )
            .where(Prescore.profile_id == profile_id, Prescore.posting_id.in_(posting_ids))
        )
        return {
            pre.posting_id: tuple(_part(d, agent or pre, weights.get(d, 0)) for d in DIMENSIONS)
            for pre, agent, weights in rows
        }


type Experience = Literal["fits", "more", "much more", "less"]


@dataclass(frozen=True)
class Fit:
    """What the row of a job in the list says about the person."""

    matched: tuple[str, ...]
    missing: tuple[str, ...]
    experience: Experience | None  # None when it cannot be told


def experience_match(
    asked_min: float | None,
    asked_max: float | None,
    own_min: float | None,
    own_max: float | None,
) -> Experience | None:
    """Whether the years a posting asks for include those of the profile. ``None`` when either
    side does not say."""
    if (asked_min is None and asked_max is None) or own_min is None or own_max is None:
        return None
    if asked_max is not None and asked_max < own_min:
        return "less"
    gap = (asked_min or 0) - own_max
    if gap <= 0:
        return "fits"
    return "more" if gap <= A_BIT_MORE else "much more"


def job_fits(engine: Engine, profile_id: int, posting_ids: Sequence[int]) -> dict[int, Fit]:
    """The skills and the experience of a whole list at once. The skills are those of the score
    that counts, as on the job's card."""
    with Session(engine) as s:
        rows = s.execute(
            select(
                Prescore,
                AgentScore,
                Posting.experience_min,
                Posting.experience_max,
                Profile.experience_min,
                Profile.experience_max,
            )
            .join(Posting, Posting.id == Prescore.posting_id)
            .join(Profile, Profile.id == Prescore.profile_id)
            .outerjoin(
                AgentScore,
                (AgentScore.posting_id == Prescore.posting_id)
                & (AgentScore.profile_id == Prescore.profile_id),
            )
            .where(Prescore.profile_id == profile_id, Prescore.posting_id.in_(posting_ids))
        )
        return {
            pre.posting_id: Fit(
                matched=tuple((agent or pre).matched_skills),
                missing=tuple((agent or pre).missing_skills),
                experience=experience_match(*years),
            )
            for pre, agent, *years in rows
        }


def _part(name: str, score: AgentScore | Prescore, weight: int) -> Part:
    """Agent scores keep a rating and a note, pre-scores a 0-1 fraction and a reason."""
    detail = score.details.get(name, {})
    rating = detail.get("rating", round(detail.get("fraction", 0) * 100))
    note = detail.get("note", detail.get("why", ""))
    return Part(name, getattr(score, name), weight, rating, note)
