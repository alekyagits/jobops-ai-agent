"""Fingerprints and idempotent upserts into ``posting`` / ``posting_source`` (R3.2, JOB-32).

A job is identified by **company, normalized title and locations**. The same role listed
twice by one company (a repost under a new requisition id) or found on two sources
gets one fingerprint, so it becomes one ``posting`` row with one ``posting_source`` row
per listing.

``store_postings`` is idempotent: it upserts on ``posting.fingerprint`` and on
``posting_source (source, external_id)``, so running it again on the same input adds
no rows. When listings disagree, the merge keeps the longest description, any known
work mode or experience range, the earliest posted date and the first apply URL.

It also sets the lifecycle label (JOB-33): ``new`` when the posting is created,
``updated`` when its merged content changed, ``reposted`` when a closed posting comes
back or a source lists it again under a new id. ``closed`` is set by
``jobops.postings.lifecycle`` after the run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from sqlalchemy import Boolean, Engine, case, func, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import ReturningInsert

from jobops.db.models import Company, Posting, PostingSource
from jobops.posting_trace import Touched
from jobops.postings.schema import NormalizedPosting
from jobops.regions import region_label

log = logging.getLogger(__name__)

#: Rows per INSERT statement; keeps parameter counts well under Postgres's limit.
BATCH = 500
#: Company name endings that differ between sources but name the same employer.
LEGAL_SUFFIX = re.compile(
    r"\b(?:inc|incorporated|llc|ltd|limited|pvt|private|plc|gmbh|corp|corporation|co|"
    r"company|technologies|technology|labs|india)\b\.?",
    re.I,
)
#: Title spellings that mean the same thing.
TITLE_WORDS: dict[str, str] = {
    "sr": "senior",
    "snr": "senior",
    "jr": "junior",
    "mgr": "manager",
    "engg": "engineer",
    "eng": "engineer",
    "dev": "developer",
    "&": "and",
}


def normalize_company(name: str) -> str:
    """Lower case, no legal suffixes or punctuation: "Example Corp Pvt. Ltd." -> "example"."""
    text = LEGAL_SUFFIX.sub(" ", name.lower())
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split()) or name.strip().lower()


def normalize_title(title: str) -> str:
    """Lower case, punctuation as spaces, common abbreviations spelled out.

    "Sr. Software Engineer - Backend" -> "senior software engineer backend". "C++",
    "C#" and ".NET" keep their symbols, so they do not collapse into "c" or "net".
    """
    text = title.lower().replace("&", " & ")
    words: list[str] = re.findall(r"\.net\b|[a-z0-9]+[+#]*|&", text)
    return " ".join(TITLE_WORDS.get(w, w) for w in words)


def fingerprint(posting: NormalizedPosting) -> str:
    return job_key(posting.company, posting.title, posting.locations)


def job_key(company: str, title: str, locations: Iterable[str]) -> str:
    """SHA-256 of company, normalized title and the sorted canonical locations."""
    key = json.dumps(
        [normalize_company(company), normalize_title(title), sorted(set(locations))],
        separators=(",", ":"),
    )
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass
class StoreReport:
    """What one ``store_postings`` call changed."""

    postings: int = 0  # distinct fingerprints written
    new: int = 0  # of those, created now
    listings: int = 0  # posting_source rows written
    reposted: int = 0  # existing postings listed again under a new id
    changed: int = 0  # existing postings whose stored content changed
    new_by_source: Counter[str] = field(default_factory=Counter[str])
    #: The same by source and region (``jobops.regions.region_label``)
    new_by_region: Counter[tuple[str, str]] = field(default_factory=Counter[tuple[str, str]])
    touched: list[Touched] = field(default_factory=list[Touched])  # new, reposted or changed


def store_postings(
    engine: Engine,
    postings: Iterable[NormalizedPosting],
    run_id: int | None = None,
    replay: bool = False,
) -> StoreReport:
    """Upsert postings and their listings in one transaction. Safe to repeat.

    ``replay`` is for re-parsing stored responses (JOB-35): content is updated, but
    nothing counts as seen now. Seen times, a listing's last run and its misses stay as
    they are, and a closed posting stays closed.
    """
    with Session(engine) as s:
        report = store_in(s, postings, run_id, replay)
        s.commit()
    if report.postings:
        log.info(
            "stored %d postings (%d new) from %d listings",
            report.postings,
            report.new,
            report.listings,
            extra={"run_id": run_id},
        )
    return report


def store_in(
    s: Session,
    postings: Iterable[NormalizedPosting],
    run_id: int | None = None,
    replay: bool = False,
) -> StoreReport:
    """``store_postings`` inside the caller's transaction."""
    # Local, as in schema.py: no double-import warning for `python -m` on that module.
    from jobops.postings.job_skills import index_jobs

    groups: dict[str, list[NormalizedPosting]] = defaultdict(list)
    for p in postings:
        groups[fingerprint(p)].append(p)
    report = StoreReport(postings=len(groups))
    if not groups:
        return report

    company_ids = dict(s.execute(select(Company.name, Company.id)).all())
    rows = [_posting_row(fp, ps, company_ids) for fp, ps in groups.items()]
    before = _content_digests(s, list(groups))
    ids: dict[str, int] = {}
    created: set[int] = set()
    for chunk in _chunks(rows):
        result = s.execute(_upsert_posting(replay).values(chunk))
        for fp, posting_id, inserted in result:
            ids[fp] = posting_id
            if inserted:
                created.add(posting_id)
                report.new += 1
                source = _best(groups[fp]).source
                places = [label for p in groups[fp] for label in p.locations]
                report.new_by_source[source] += 1
                report.new_by_region[source, region_label(places)] += 1
    reposted = [] if replay else _relisted(s, groups, ids, created)

    listings = {
        (p.source, p.external_id): {
            "posting_id": ids[fp],
            "source": p.source,
            "external_id": p.external_id,
            "added_by": p.added_by,
            "url": p.apply_url,
            "last_run_id": run_id,
        }
        for fp, ps in groups.items()
        for p in ps
    }
    for chunk in _chunks(list(listings.values())):
        s.execute(_upsert_listing(replay).values(chunk))
    report.listings = len(listings)
    if reposted:
        s.execute(
            update(Posting)
            .where(Posting.id.in_(reposted))
            .values(status="reposted", closed_at=None)
        )
    report.reposted = len(reposted)
    after = _content_digests(s, list(before))
    changed = {fp for fp, digest in before.items() if after.get(fp) != digest}
    report.changed = len(changed)
    for fp, posting_id in ids.items():
        change = (
            "new"
            if posting_id in created
            else "reposted"
            if posting_id in reposted
            else "updated"
            if fp in changed
            else None
        )
        if change:
            best = _best(groups[fp])
            report.touched.append(Touched(posting_id, fp, change, best.source, best.external_id))
    index_jobs(s, created | {ids[fp] for fp in changed})
    return report


def add_listing(
    s: Session, posting_id: int, source: str, external_id: str, url: str, added_by: int
) -> None:
    """One more personal listing of a posting that is stored already, whose content stays."""
    row = {
        "posting_id": posting_id,
        "source": source,
        "external_id": external_id,
        "added_by": added_by,
        "url": url,
        "last_run_id": None,
    }
    s.execute(_upsert_listing().values(row))


def _content_digests(s: Session, fingerprints: list[str]) -> dict[str, str]:
    """md5 of the merged content of existing postings, to count real changes."""
    content = func.md5(
        func.concat_ws(
            "|",
            Posting.description_text,
            Posting.work_mode,
            Posting.experience_min,
            Posting.experience_max,
            func.array_to_string(Posting.locations, ";"),
        )
    )
    digests: dict[str, str] = {}
    for chunk in _chunks(fingerprints):
        rows = s.execute(select(Posting.fingerprint, content).where(Posting.fingerprint.in_(chunk)))
        digests.update({fp: digest for fp, digest in rows})
    return digests


def _relisted(
    s: Session, groups: dict[str, list[NormalizedPosting]], ids: dict[str, int], created: set[int]
) -> list[int]:
    """Existing postings that a source now lists under an id it has not used for them.

    That is a repost: the company took the job down and put it up again, or opened a
    new requisition for the same role. A new *source* for the job is not a repost.
    """
    existing = [pid for pid in ids.values() if pid not in created]
    known: dict[int, set[tuple[str, str]]] = defaultdict(set)
    for chunk in _chunks(existing):
        rows = s.execute(
            select(PostingSource.posting_id, PostingSource.source, PostingSource.external_id).where(
                PostingSource.posting_id.in_(chunk)
            )
        )
        for posting_id, source, external_id in rows:
            known[posting_id].add((source, external_id))
    reposted: list[int] = []
    for fp, group in groups.items():
        pid = ids[fp]
        if pid in created:
            continue
        sources = {src for src, _ in known[pid]}
        if any(
            (p.source, p.external_id) not in known[pid]
            and p.source in sources
            and p.added_by is None  # two people who add the same job do not repost it
            for p in group
        ):
            reposted.append(pid)
    return reposted


def _best(group: list[NormalizedPosting]) -> NormalizedPosting:
    """The listing that speaks for the group: the longest description wins."""
    return max(group, key=lambda p: len(p.description_text or ""))


def _posting_row(
    fp: str, group: list[NormalizedPosting], company_ids: dict[str, int]
) -> dict[str, object]:
    best = _best(group)
    known_mode = next((p.work_mode for p in group if p.work_mode != "unknown"), "unknown")
    with_exp = next(
        (p for p in group if p.experience_min is not None or p.experience_max is not None), best
    )
    dates = [p.posted_at for p in group if p.posted_at]
    return {
        "fingerprint": fp,
        "company_id": best.company_id or company_ids.get(best.company),
        "company_name": best.company,
        "title": best.title,
        "locations": list(best.locations),
        "work_mode": known_mode,
        "experience_min": with_exp.experience_min,
        "experience_max": with_exp.experience_max,
        "skills": sorted({s for p in group for s in p.skills}),
        "description_html": best.description_html,
        "description_text": best.description_text,
        "apply_url": best.apply_url,
        "posted_at": min(dates) if dates else None,
    }


def _upsert_posting(replay: bool = False) -> ReturningInsert[str, int, bool]:
    stmt = insert(Posting)
    new, old = stmt.excluded, Posting.__table__.c
    longer = func.length(func.coalesce(new.description_text, "")) >= func.length(
        func.coalesce(old.description_text, "")
    )
    has_exp = new.experience_min.is_not(None) | new.experience_max.is_not(None)
    merged = {
        "work_mode": case((new.work_mode != "unknown", new.work_mode), else_=old.work_mode),
        "experience_min": case((has_exp, new.experience_min), else_=old.experience_min),
        "experience_max": case((has_exp, new.experience_max), else_=old.experience_max),
        "skills": case((func.cardinality(new.skills) > 0, new.skills), else_=old.skills),
        "description_html": case((longer, new.description_html), else_=old.description_html),
        "description_text": case((longer, new.description_text), else_=old.description_text),
    }
    # SET expressions see the row as it was, so this compares old values with merged ones.
    changed = or_(
        *(old[name].is_distinct_from(value) for name, value in merged.items() if name != "skills")
    )
    seen: dict[str, object] = {
        "last_seen_at": func.now(),
        "status": case(
            (old.status == "closed", "reposted"),
            (changed, "updated"),
            else_=old.status,
        ),
        "closed_at": None,
    }
    if replay:  # nothing was seen now; a closed posting stays closed
        seen = {
            "status": case(
                (old.status == "closed", old.status),
                (changed, "updated"),
                else_=old.status,
            )
        }
    return stmt.on_conflict_do_update(
        index_elements=[Posting.fingerprint],
        set_={
            **merged,
            "company_id": func.coalesce(old.company_id, new.company_id),
            "posted_at": func.least(old.posted_at, new.posted_at),
            **seen,
        },
    ).returning(
        Posting.fingerprint,
        Posting.id,
        literal_column("xmax = 0", Boolean).label("inserted"),  # true when the row was inserted
    )


def _upsert_listing(replay: bool = False) -> Insert:
    stmt = insert(PostingSource)
    new = stmt.excluded
    seen: dict[str, object] = {
        "last_run_id": new.last_run_id,
        "last_seen_at": func.now(),
        "missed_runs": 0,
    }
    return stmt.on_conflict_do_update(
        constraint="uq_posting_source_source_external_id",
        set_={"posting_id": new.posting_id, "url": new.url, **({} if replay else seen)},
    )


def _chunks[T](rows: list[T]) -> Iterator[list[T]]:
    for start in range(0, len(rows), BATCH):
        yield rows[start : start + BATCH]
