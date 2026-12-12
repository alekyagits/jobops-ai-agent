"""``python -m jobops.scoring score|top``: compute pre-scores and show the best postings."""

from __future__ import annotations

import argparse
import logging

from jobops.scoring.prescore import score_stale, top
from jobops.scoring.rules import DIMENSIONS

SHORT = {"role_fit": "role", "skills": "skills", "experience": "exp", "location": "loc"}


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.scoring", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("score", help="score new or changed postings for every profile")
    sc.add_argument("--profile", action="append", help="only this profile id (repeatable)")
    sc.add_argument("--all", action="store_true", help="re-score everything, changed or not")
    tp = sub.add_parser("top", help="a profile's best postings with their breakdown")
    tp.add_argument("--profile", required=True)
    tp.add_argument("-n", type=int, default=20)
    tp.add_argument("--why", action="store_true", help="show the reason for each dimension")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    from jobops.db import make_engine

    engine = make_engine()
    try:
        if a.cmd == "score":
            r = score_stale(engine, a.profile, force=a.all)
            if not r.profiles:
                raise SystemExit("no profiles yet: copy profiles/example.yaml and `make profiles`")
            print(f"{', '.join(r.profiles)}: {r.scored} scored, {r.unchanged} unchanged")
            return
        ranked = top(engine, a.profile, a.n)
    except LookupError as err:
        raise SystemExit(str(err)) from err
    finally:
        engine.dispose()

    if not ranked:
        print(f"no scores for {a.profile} yet: run `python -m jobops.scoring score`")
    for i, r in enumerate(ranked, 1):
        parts = " ".join(f"{SHORT.get(d, 'fresh')} {r.points[d]:g}" for d in DIMENSIONS)
        print(f"{i:>2}. {r.total:5.1f}  {r.title}  ({r.company})")
        print(f"           {parts} | {'; '.join(r.locations)} {r.work_mode}")
        if r.matched_skills or r.missing_skills:
            print(
                f"           has: {', '.join(r.matched_skills) or '-'}"
                f" | missing: {', '.join(r.missing_skills) or '-'}"
            )
        if a.why:
            for d in DIMENSIONS:
                print(f"           {d}: {r.details.get(d, {}).get('why', '')}")
        print(f"           {r.apply_url}")


if __name__ == "__main__":
    main()
