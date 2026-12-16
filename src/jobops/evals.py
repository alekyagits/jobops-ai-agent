"""Eval set and ranking quality (JOB-39).

You label postings for a profile as **good** (would apply), **maybe** or **bad**. After
every ingest run, and on demand, the labelled postings are ranked by the current
pre-score rules and weights, and the result is stored in ``eval_result``:

* **precision@10**: the top 10's gain (good 1, maybe 0.5, bad 0) over min(10, labelled).
  0.7 means 7 of the 10 best-ranked labelled postings are ones you would apply to.
* **good in bottom half**: good postings the rules rank low, i.e. fits they miss.

Each label keeps a snapshot of the posting as it was when labelled, and is scored as of
that moment, so the eval set gives the same answer for the same rules even after the
posting closes or is deleted. Only rule and profile changes move the number.

Labelling: export a spreadsheet, fill in the ``label`` column, import it; or label one at
a time in the terminal. Both write the same table. Exports go to ``profiles/labels/``,
which is git-ignored like the profiles: labels are personal.

    python -m jobops.evals export --profile ID [-n 200]   # CSV to label
    python -m jobops.evals import FILE --profile ID
    python -m jobops.evals label --profile ID [-n 20]     # one at a time
    python -m jobops.evals report --profile ID            # latest result and history
    python -m jobops.evals run [--profile ID]             # evaluate now
"""

from __future__ import annotations

import argparse
import csv
import logging
import random
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from opentelemetry import trace
from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import EVAL_LABELS, EvalLabel, EvalResult, Posting, Prescore, Profile
from jobops.scoring.prescore import load_profile_facts
from jobops.scoring.rules import RULES_VERSION, PostingFacts, prescore

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

LABELS_DIR = Path("profiles") / "labels"
GAIN = {"good": 1.0, "maybe": 0.5, "bad": 0.0}
SHORTHAND = {"g": "good", "m": "maybe", "b": "bad"}
TOP_K = 10
#: Share of the sample from the top, middle and bottom of the current ranking. Labelling
#: only top postings would never reveal good ones the rules rank low.
STRATA = (0.3, 0.4, 0.3)
CSV_COLUMNS = (
    "label",
    "note",
    "score",
    "title",
    "company",
    "locations",
    "work_mode",
    "experience",
    "skills",
    "apply_url",
    "fingerprint",
)


class EvalError(ValueError):
    """A label file or request that cannot be used."""


# --- labels ----------------------------------------------------------------------------


def parse_label(raw: str) -> str | None:
    """``"Good"``, ``"g"`` -> ``"good"``; blank -> None (not labelled yet)."""
    text = raw.strip().casefold()
    if not text:
        return None
    label = SHORTHAND.get(text, text)
    if label not in EVAL_LABELS:
        raise EvalError(f"unknown label {raw.strip()!r}: use good, maybe or bad (g/m/b)")
    return label


def snapshot(p: Posting) -> dict[str, Any]:
    """The fields the pre-score reads, plus enough to recognise the posting."""
    posted = p.posted_at or p.first_seen_at
    return {
        "title": p.title,
        "company": p.company_name,
        "skills": list(p.skills),
        "experience_min": p.experience_min,
        "experience_max": p.experience_max,
        "locations": list(p.locations),
        "work_mode": p.work_mode,
        "posted_at": posted.isoformat() if posted else None,
        "apply_url": p.apply_url,
    }


def _facts(snap: dict[str, Any]) -> PostingFacts:
    posted = snap.get("posted_at")
    return PostingFacts(
        title=snap["title"],
        skills=tuple(snap.get("skills", ())),
        experience_min=snap.get("experience_min"),
        experience_max=snap.get("experience_max"),
        locations=tuple(snap.get("locations", ())),
        work_mode=snap.get("work_mode", "unknown"),
        posted_at=datetime.fromisoformat(posted) if posted else None,
    )


def _profile_id(s: Session, slug: str) -> int:
    pid = s.scalar(select(Profile.id).where(Profile.slug == slug))
    if pid is None:
        raise LookupError(f"no such profile: {slug} (run `make profiles`)")
    return pid


def save_labels(
    engine: Engine,
    profile: str,
    labels: dict[str, tuple[str, str | None]],
    now: datetime | None = None,
) -> int:
    """Store labels by posting fingerprint: {fingerprint: (label, note)}. Relabelling
    replaces the label and refreshes the snapshot. Unknown fingerprints are an error."""
    if not labels:
        return 0
    now = now or datetime.now(UTC)
    with Session(engine) as s:
        store_labels(s, _profile_id(s, profile), labels, now)
        s.commit()
    return len(labels)


def store_labels(
    s: Session, pid: int, labels: dict[str, tuple[str, str | None]], now: datetime
) -> None:
    """``save_labels`` inside the caller's transaction."""
    postings = {
        p.fingerprint: p
        for p in s.scalars(select(Posting).where(Posting.fingerprint.in_(list(labels))))
    }
    unknown = sorted(set(labels) - set(postings))
    if unknown:
        raise EvalError(
            f"{len(unknown)} postings are no longer stored (closed and deleted?): "
            + ", ".join(fp[:12] for fp in unknown[:5])
        )
    rows = [
        {
            "profile_id": pid,
            "posting_id": postings[fp].id,
            "fingerprint": fp,
            "label": label,
            "note": note or None,
            "snapshot": snapshot(postings[fp]),
            "labelled_at": now,
        }
        for fp, (label, note) in labels.items()
    ]
    stmt = insert(EvalLabel).values(rows)
    s.execute(
        stmt.on_conflict_do_update(
            constraint="uq_eval_label_profile_id_fingerprint",
            set_={c: stmt.excluded[c] for c in ("posting_id", "label", "note", "snapshot")}
            | {"labelled_at": stmt.excluded.labelled_at},
        )
    )


# --- sampling and the spreadsheet ------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    fingerprint: str
    score: float
    title: str
    company: str
    locations: list[str]
    work_mode: str
    experience: str
    skills: list[str]
    apply_url: str


def sample(engine: Engine, profile: str, n: int = 200, seed: int = 39) -> list[Candidate]:
    """Unlabelled open postings that have a pre-score, spread over the ranking: 30% from
    the top, 40% from the middle, 30% from the bottom. The same seed gives the same set."""
    with Session(engine) as s:
        pid = _profile_id(s, profile)
        labelled = select(EvalLabel.fingerprint).where(EvalLabel.profile_id == pid)
        rows = s.execute(
            select(Posting, Prescore.total)
            .join(Prescore, Prescore.posting_id == Posting.id)
            .where(
                Prescore.profile_id == pid,
                Posting.status != "closed",
                Posting.fingerprint.not_in(labelled),
            )
            .order_by(Prescore.total.desc(), Posting.id)
        ).all()
        ranked = [_candidate(p, total) for p, total in rows]
    if not ranked:
        raise EvalError(f"nothing to label for {profile}: run `make prescore` first")
    rng = random.Random(seed)  # noqa: S311 - sampling, not security
    n = min(n, len(ranked))
    cut1, cut2 = round(len(ranked) * STRATA[0]), round(len(ranked) * (STRATA[0] + STRATA[1]))
    parts = (ranked[:cut1], ranked[cut1:cut2], ranked[cut2:])
    top, bottom = round(n * STRATA[0]), round(n * STRATA[2])
    picked: list[Candidate] = []
    for part, quota in zip(parts, (top, n - top - bottom, bottom), strict=True):
        picked += rng.sample(part, min(len(part), quota))
    # A stratum smaller than its quota: fill up from what is left, so n is exact.
    chosen = {c.fingerprint for c in picked}
    rest = [c for c in ranked if c.fingerprint not in chosen]
    picked += rng.sample(rest, n - len(picked))
    return sorted(picked, key=lambda c: (-c.score, c.fingerprint))


def _candidate(p: Posting, total: float) -> Candidate:
    lo, hi = p.experience_min, p.experience_max
    if lo is None and hi is None:
        experience = ""
    elif hi is None:
        experience = f"{lo:g}+ yrs"
    else:
        experience = f"{lo if lo is not None else 0:g}-{hi:g} yrs"
    return Candidate(
        fingerprint=p.fingerprint,
        score=total,
        title=p.title,
        company=p.company_name,
        locations=list(p.locations),
        work_mode=p.work_mode,
        experience=experience,
        skills=list(p.skills),
        apply_url=p.apply_url,
    )


def export_csv(
    engine: Engine, profile: str, path: Path | None = None, n: int = 200, seed: int = 39
) -> tuple[Path, int]:
    """Write a CSV to label in a spreadsheet; the ``label`` column starts empty."""
    rows = sample(engine, profile, n, seed)
    path = path or LABELS_DIR / f"{profile}-{date.today().isoformat()}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig: Excel then shows non-ASCII titles correctly.
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(CSV_COLUMNS)
        for c in rows:
            w.writerow(
                [
                    "",
                    "",
                    f"{c.score:g}",
                    c.title,
                    c.company,
                    "; ".join(c.locations),
                    c.work_mode,
                    c.experience,
                    ", ".join(c.skills),
                    c.apply_url,
                    c.fingerprint,
                ]
            )
    return path, len(rows)


@dataclass
class ImportReport:
    saved: int = 0
    blank: int = 0
    counts: Counter[str] = field(default_factory=Counter[str])


def import_csv(engine: Engine, profile: str, path: Path) -> ImportReport:
    """Read a labelled CSV. Blank labels are skipped; any bad row stops the whole import."""
    report = ImportReport()
    labels: dict[str, tuple[str, str | None]] = {}
    problems: list[str] = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = {"label", "fingerprint"} - set(reader.fieldnames or ())
        if missing:
            raise EvalError(f"{path}: missing column(s) {', '.join(sorted(missing))}")
        for line, row in enumerate(reader, start=2):
            try:
                label = parse_label(row.get("label") or "")
            except EvalError as err:
                problems.append(f"line {line}: {err}")
                continue
            if label is None:
                report.blank += 1
                continue
            fp = (row.get("fingerprint") or "").strip()
            if len(fp) != 64:
                problems.append(f"line {line}: fingerprint is missing or cut short")
                continue
            labels[fp] = (label, (row.get("note") or "").strip() or None)
            report.counts[label] += 1
    if problems:
        raise EvalError(f"{path}: nothing imported\n  " + "\n  ".join(problems))
    report.saved = save_labels(engine, profile, labels)
    return report


def label_interactively(
    engine: Engine,
    profile: str,
    n: int = 20,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
) -> Counter[str]:
    """Show unlabelled postings one at a time: g/m/b to label, s to skip, q to stop.
    Each answer is saved straight away, so stopping keeps what was done."""
    done: Counter[str] = Counter()
    candidates = sample(engine, profile, n)
    for i, c in enumerate(candidates, 1):
        say(f"\n[{i}/{len(candidates)}] {c.title}  ({c.company})  pre-score {c.score:g}")
        say(f"  {'; '.join(c.locations)} {c.work_mode} | {c.experience or 'years not stated'}")
        say(f"  skills: {', '.join(c.skills) or '-'}")
        say(f"  {c.apply_url}")
        while True:
            answer = ask("  good / maybe / bad / skip / quit [g/m/b/s/q]: ").strip().casefold()
            if answer in ("q", "quit"):
                return done
            if answer in ("s", "skip"):
                break
            try:
                label = parse_label(answer)
            except EvalError as err:
                say(f"  {err}")
                continue
            if label:
                save_labels(engine, profile, {c.fingerprint: (label, None)})
                done[label] += 1
                break
    return done


# --- evaluation ------------------------------------------------------------------------


@dataclass(frozen=True)
class Ranked:
    fingerprint: str
    label: str
    total: float
    title: str
    company: str
    why: dict[str, str]


@dataclass(frozen=True)
class Evaluation:
    labelled: int
    counts: dict[str, int]
    precision_at_10: float
    good_in_bottom_half: int
    ranking: list[Ranked]


def precision_at_k(labels_in_rank_order: Sequence[str], k: int = TOP_K) -> float:
    """Mean gain of the top k (good 1, maybe 0.5, bad 0); 0 when nothing is labelled."""
    top = labels_in_rank_order[:k]
    return round(sum(GAIN[label] for label in top) / len(top), 3) if top else 0.0


def evaluate(engine: Engine, profile: str) -> Evaluation:
    """Rank a profile's labelled postings with the current rules and profile."""
    with Session(engine) as s:
        pid = _profile_id(s, profile)
        facts = load_profile_facts(s, [profile])[0].facts
        labels = s.scalars(select(EvalLabel).where(EvalLabel.profile_id == pid)).all()
        items = [(lab.fingerprint, lab.label, lab.snapshot, lab.labelled_at) for lab in labels]
    ranking: list[Ranked] = []
    for fp, label, snap, at in items:
        b = prescore(_facts(snap), facts, now=at)  # as of labelling: freshness is stable
        ranking.append(Ranked(fp, label, b.total, snap["title"], snap.get("company", ""), b.notes))
    ranking.sort(key=lambda r: (-r.total, r.fingerprint))
    order = [r.label for r in ranking]
    half = len(ranking) // 2
    return Evaluation(
        labelled=len(ranking),
        counts={label: order.count(label) for label in EVAL_LABELS},
        precision_at_10=precision_at_k(order),
        good_in_bottom_half=sum(1 for r in ranking[len(ranking) - half :] if r.label == "good")
        if half
        else 0,
        ranking=ranking,
    )


def misses(ev: Evaluation, n: int = 5) -> dict[str, list[Ranked]]:
    """Where the rules disagree most with the labels: bad ranked high, good ranked low."""
    return {
        "bad_ranked_high": [r for r in ev.ranking if r.label == "bad"][:n],
        "good_ranked_low": [r for r in reversed(ev.ranking) if r.label == "good"][:n],
    }


def _brief(rank: int, r: Ranked) -> dict[str, Any]:
    return {"rank": rank, "label": r.label, "total": r.total, "title": r.title, "why": r.why}


def record(engine: Engine, profile: str, run_id: int | None = None) -> EvalResult | None:
    """Evaluate and store the result; None when the profile has no labels yet."""
    ev = evaluate(engine, profile)
    if not ev.labelled:
        return None
    position = {r.fingerprint: i for i, r in enumerate(ev.ranking, 1)}
    with tracer.start_as_current_span("eval") as span, Session(engine) as s:
        prof = s.scalars(select(Profile).where(Profile.slug == profile)).one()
        result = EvalResult(
            profile_id=prof.id,
            run_id=run_id,
            labelled=ev.labelled,
            good=ev.counts["good"],
            maybe=ev.counts["maybe"],
            bad=ev.counts["bad"],
            precision_at_10=ev.precision_at_10,
            good_in_bottom_half=ev.good_in_bottom_half,
            rules_version=RULES_VERSION,
            weights=dict(prof.weights),
            details={
                "top": [_brief(i, r) for i, r in enumerate(ev.ranking[:TOP_K], 1)],
                **{
                    key: [_brief(position[r.fingerprint], r) for r in rows]
                    for key, rows in misses(ev).items()
                },
            },
        )
        s.add(result)
        s.commit()
        s.refresh(result)
        s.expunge(result)
        span.set_attribute("jobops.eval.profile", profile)
        span.set_attribute("jobops.eval.precision_at_10", ev.precision_at_10)
    log.info(
        "eval %s: precision@10 %.2f over %d labels, %d good in bottom half",
        profile,
        ev.precision_at_10,
        ev.labelled,
        ev.good_in_bottom_half,
        extra={"run_id": run_id},
    )
    return result


def record_all(engine: Engine, run_id: int | None = None) -> list[EvalResult]:
    """Evaluate every profile that has labels (after an ingest run)."""
    with Session(engine) as s:
        slugs = s.scalars(
            select(Profile.slug)
            .where(Profile.id.in_(select(EvalLabel.profile_id)))
            .order_by(Profile.slug)
        ).all()
    return [r for slug in slugs if (r := record(engine, slug, run_id))]


def history(engine: Engine, profile: str, n: int = 10) -> list[EvalResult]:
    with Session(engine) as s:
        pid = _profile_id(s, profile)
        rows = s.scalars(
            select(EvalResult)
            .where(EvalResult.profile_id == pid)
            .order_by(EvalResult.evaluated_at.desc(), EvalResult.id.desc())
            .limit(n)
        ).all()
        for row in rows:
            s.expunge(row)
        return list(rows)


# --- command line ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.evals", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("export", help="write a CSV of postings to label")
    ex.add_argument("--profile", required=True)
    ex.add_argument("-n", type=int, default=200)
    ex.add_argument("--out", type=Path)
    im = sub.add_parser("import", help="read a labelled CSV")
    im.add_argument("file", type=Path)
    im.add_argument("--profile", required=True)
    lb = sub.add_parser("label", help="label postings one at a time")
    lb.add_argument("--profile", required=True)
    lb.add_argument("-n", type=int, default=20)
    rp = sub.add_parser("report", help="latest result, history and worst misses")
    rp.add_argument("--profile", required=True)
    rn = sub.add_parser("run", help="evaluate now and store the result")
    rn.add_argument("--profile")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    from jobops.db import make_engine

    engine = make_engine()
    try:
        if a.cmd == "export":
            path, count = export_csv(engine, a.profile, a.out, a.n)
            print(f"wrote {count} postings to {path}")
            print("fill in the label column (good / maybe / bad), then:")
            print(f"  python -m jobops.evals import {path} --profile {a.profile}")
        elif a.cmd == "import":
            r = import_csv(engine, a.profile, a.file)
            counts = ", ".join(f"{r.counts[k]} {k}" for k in EVAL_LABELS)
            print(f"saved {r.saved} labels ({counts}); {r.blank} rows left blank")
            _print_result(record(engine, a.profile))
        elif a.cmd == "label":
            done = label_interactively(engine, a.profile, a.n)
            print(f"\nsaved {sum(done.values())} labels")
            _print_result(record(engine, a.profile))
        elif a.cmd == "run":
            results = [record(engine, a.profile)] if a.profile else record_all(engine)
            if not any(results):
                print("no labels yet: python -m jobops.evals export --profile <id>")
            for result in results:
                _print_result(result)
        else:
            _report(engine, a.profile)
    except (LookupError, EvalError) as err:
        raise SystemExit(str(err)) from err
    finally:
        engine.dispose()


def _print_result(r: EvalResult | None) -> None:
    if r is None:
        return
    print(
        f"precision@10 {r.precision_at_10:.2f} over {r.labelled} labels "
        f"({r.good} good, {r.maybe} maybe, {r.bad} bad); "
        f"{r.good_in_bottom_half} good ranked in the bottom half"
    )


def _report(engine: Engine, profile: str) -> None:
    rows = history(engine, profile)
    if not rows:
        print(f"no results for {profile} yet: label some postings first (export / label)")
        return
    latest = rows[0]
    _print_result(latest)
    print("\nhistory (newest first):")
    for r in rows:
        when = r.evaluated_at.astimezone().strftime("%Y-%m-%d %H:%M")
        run = f"run {r.run_id}" if r.run_id else "manual"
        print(
            f"  {when}  {r.precision_at_10:.2f}  {r.labelled:>3} labels"
            f"  rules v{r.rules_version}  {run}"
        )
    for key, title in (
        ("bad_ranked_high", "bad, but ranked high"),
        ("good_ranked_low", "good, but ranked low"),
    ):
        items = latest.details.get(key, [])
        if items:
            print(f"\n{title}:")
            for item in items:
                why = item.get("why", {}).get("role_fit", "")
                print(f"  #{item['rank']:<3} {item['total']:5.1f}  {item['title']}  ({why})")


if __name__ == "__main__":
    main()
