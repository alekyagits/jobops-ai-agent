"""Store pre-scores (JOB-38): score what is new or changed, for every profile.

``score_stale`` scores each open posting for each profile when there is no score yet,
when anything the score depends on changed (posting fields, the profile file including
its experience bank, the rules version), or when the score is a day old, since freshness
moves with time. Unchanged pairs are skipped, so it is cheap to run after every ingest.

Closed postings are not scored; their old scores stay until retention deletes the
posting (the ``prescore`` rows go with it).

    python -m jobops.scoring score [--profile ID] [--all]
    python -m jobops.scoring top --profile ID [-n 20]
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from opentelemetry import trace
from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import ExperienceEntry, Posting, PostingSource, Prescore, Profile
from jobops.postings.area import own_regions, switched_on
from jobops.postings.work_rules import closed_to_visas, find_rules, only_in_the_us
from jobops.scoring.listed import for_regions, is_listed
from jobops.scoring.rules import (
    DIMENSIONS,
    RULES_VERSION,
    Breakdown,
    PostingFacts,
    ProfileFacts,
    prescore,
    profile_facts,
)

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: A score older than this is recomputed even when nothing changed (freshness).
MAX_AGE = timedelta(days=1)
BATCH = 500


@dataclass
class ScoreReport:
    scored: int = 0  # pairs (posting, profile) written
    unchanged: int = 0  # pairs skipped: score is current
    profiles: list[str] = field(default_factory=list[str])


@dataclass(frozen=True)
class ProfileRow:
    id: int
    slug: str
    user_id: int
    digest: str
    facts: ProfileFacts


def bank_skills(entries: Sequence[tuple[str, str, Sequence[str]]]) -> list[str]:
    """Skills in a bank: skill entries by name, plus every skill a bullet lists."""
    found: dict[str, str] = {}
    for kind, text, skills in entries:
        for name in ([text] if kind == "skill" else []) + list(skills):
            found.setdefault(name.casefold(), name)
    return sorted(found.values(), key=str.casefold)


def load_profile_facts(s: Session, slugs: Sequence[str] | None) -> list[ProfileRow]:
    query = select(Profile).order_by(Profile.slug)
    if slugs:
        query = query.where(Profile.slug.in_(slugs))
    rows: list[ProfileRow] = []
    for p in s.scalars(query):
        entries = s.execute(
            select(ExperienceEntry.kind, ExperienceEntry.text, ExperienceEntry.skills).where(
                ExperienceEntry.profile_id == p.id
            )
        ).all()
        places = switched_on(p.locations)
        facts = profile_facts(
            p.target_roles,
            p.experience_min,
            p.experience_max,
            places,
            p.weights,
            bank_skills([(k, t, sk) for k, t, sk in entries]),
            p.visa_sponsorship_needed,
        )
        digest = p.content_sha256
        if len(places) < len(p.locations):  # scored again when its region is switched on
            digest += ":" + ",".join(str(place["city"]) for place in places)
        rows.append(ProfileRow(p.id, p.slug, p.user_id, digest, facts))
    if slugs and len(rows) < len(set(slugs)):
        missing = sorted(set(slugs) - {r.slug for r in rows})
        raise LookupError(f"no such profile: {', '.join(missing)} (run `make profiles`)")
    return rows


def _facts(p: Posting) -> PostingFacts:
    return PostingFacts(
        title=p.title,
        skills=tuple(p.skills),
        experience_min=p.experience_min,
        experience_max=p.experience_max,
        locations=tuple(p.locations),
        work_mode=p.work_mode,
        posted_at=p.posted_at or p.first_seen_at,
    )


def _for_visas(posting: Posting, facts: PostingFacts, regions: Collection[str]) -> PostingFacts:
    """The facts for someone who needs a visa sponsor, and wants to work in these regions."""
    if only_in_the_us(posting.locations, regions):
        return replace(facts, closed_to_visas=closed_to_visas(find_rules(posting.description_text)))
    return facts


def inputs_digest(posting: PostingFacts, profile_digest: str) -> str:
    """Everything a score depends on except the clock."""
    data = [
        RULES_VERSION,
        profile_digest,
        posting.title,
        list(posting.skills),
        posting.experience_min,
        posting.experience_max,
        list(posting.locations),
        posting.work_mode,
        posting.posted_at.isoformat() if posting.posted_at else None,
    ]
    if posting.closed_to_visas:
        data.append("closed to visas")
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _row(
    posting_id: int, profile_id: int, b: Breakdown, digest: str, now: datetime
) -> dict[str, Any]:
    return {
        "posting_id": posting_id,
        "profile_id": profile_id,
        "total": b.total,
        **{d: b.points[d] for d in DIMENSIONS},
        "matched_skills": list(b.matched_skills),
        "missing_skills": list(b.missing_skills),
        "details": {d: {"fraction": b.fractions[d], "why": b.notes.get(d, "")} for d in DIMENSIONS},
        "rules_version": RULES_VERSION,
        "inputs_sha256": digest,
        "scored_at": now,
    }


def _only_for(s: Session) -> dict[int, set[int]]:
    """Postings that no board lists, with the users who added them by hand."""
    rows = s.execute(
        select(PostingSource.posting_id, func.array_agg(PostingSource.added_by.distinct()))
        .group_by(PostingSource.posting_id)
        .having(func.bool_and(PostingSource.added_by.is_not(None)))
    )
    return {posting_id: {u for u in users if u is not None} for posting_id, users in rows}


def score_stale(
    engine: Engine,
    profiles: Sequence[str] | None = None,
    force: bool = False,
    now: datetime | None = None,
) -> ScoreReport:
    """Score open postings that have no current score, for the given profiles (default all)."""
    now = now or datetime.now(UTC)
    report = ScoreReport()
    with tracer.start_as_current_span("prescore") as span, Session(engine) as s:
        targets = load_profile_facts(s, profiles)
        report.profiles = [p.slug for p in targets]
        if not targets:
            log.info("prescore: no profiles yet (run `make profiles`)")
            return report
        postings = s.scalars(select(Posting).where(Posting.status != "closed")).all()
        current = {
            (posting_id, profile_id): (digest, scored_at)
            for posting_id, profile_id, digest, scored_at in s.execute(
                select(
                    Prescore.posting_id,
                    Prescore.profile_id,
                    Prescore.inputs_sha256,
                    Prescore.scored_at,
                ).where(Prescore.profile_id.in_([p.id for p in targets]))
            )
        }
        only_for = _only_for(s)
        rows: list[dict[str, Any]] = []
        for posting in postings:
            shared = _facts(posting)
            for prof in targets:
                if posting.id in only_for and prof.user_id not in only_for[posting.id]:
                    continue
                facts = shared
                if prof.facts.needs_sponsorship:
                    facts = _for_visas(posting, shared, {p.region for p in prof.facts.places})
                digest = inputs_digest(facts, prof.digest)
                old = current.get((posting.id, prof.id))
                if not force and old and old[0] == digest and now - old[1] < MAX_AGE:
                    report.unchanged += 1
                    continue
                rows.append(
                    _row(posting.id, prof.id, prescore(facts, prof.facts, now), digest, now)
                )
        for start in range(0, len(rows), BATCH):
            stmt = insert(Prescore).values(rows[start : start + BATCH])
            s.execute(
                stmt.on_conflict_do_update(
                    constraint="uq_prescore_posting_id_profile_id",
                    set_={
                        c: stmt.excluded[c]
                        for c in rows[0]
                        if c not in ("posting_id", "profile_id")
                    },
                )
            )
        s.commit()
        report.scored = len(rows)
        span.set_attribute("jobops.prescore.scored", report.scored)
        span.set_attribute("jobops.prescore.unchanged", report.unchanged)
    log.info(
        "prescore: %d scored, %d unchanged for %s",
        report.scored,
        report.unchanged,
        ", ".join(report.profiles),
    )
    return report


@dataclass(frozen=True)
class Ranked:
    total: float
    points: dict[str, float]
    title: str
    company: str
    locations: list[str]
    work_mode: str
    apply_url: str
    matched_skills: list[str]
    missing_skills: list[str]
    details: dict[str, Any]


def top(engine: Engine, profile: str, n: int = 20, now: datetime | None = None) -> list[Ranked]:
    """A profile's best recent open postings by pre-score, highest first."""
    with Session(engine) as s:
        found = s.execute(
            select(Profile.id, Profile.locations).where(Profile.slug == profile)
        ).one_or_none()
        if found is None:
            raise LookupError(f"no such profile: {profile} (run `make profiles`)")
        rows = s.execute(
            select(Prescore, Posting)
            .join(Posting, Posting.id == Prescore.posting_id)
            .where(
                Prescore.profile_id == found.id,
                is_listed(now or datetime.now(UTC)),
                for_regions(own_regions(found.locations)),
            )
            .order_by(Prescore.total.desc(), Posting.posted_at.desc().nulls_last(), Posting.id)
            .limit(n)
        ).all()
        return [
            Ranked(
                total=sc.total,
                points={d: getattr(sc, d) for d in DIMENSIONS},
                title=p.title,
                company=p.company_name,
                locations=list(p.locations),
                work_mode=p.work_mode,
                apply_url=p.apply_url,
                matched_skills=list(sc.matched_skills),
                missing_skills=list(sc.missing_skills),
                details=dict(sc.details),
            )
            for sc, p in rows
        ]
