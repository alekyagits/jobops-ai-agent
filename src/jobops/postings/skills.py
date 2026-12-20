"""Skills taxonomy (JOB-37): find skills in postings and match them to the experience bank.

``src/jobops/data/skills.yaml`` lists each skill once under a canonical name ("Kubernetes")
with the other ways people write it ("k8s", "EKS"). Three things use it:

* ``extract_skills`` reads a posting's title and description and returns the canonical
  names it mentions. ``from_source`` fills ``NormalizedPosting.skills`` with it.
* ``search_skills`` finds those and the tools only the skill search knows (``scored: false``
  in the file), for the table ``job_skills``. Scores never see the extra ones.
* ``canonical_skill`` maps a name from the experience bank ("k8s") to the same canonical
  name, so ``match_skills`` can compare a posting's skills with a profile's.

Matching is whole-word and case-insensitive, longest spelling first, so "Google Cloud
Platform" is one match (GCP) and "Java" does not match inside "JavaScript". Words that are
also ordinary English ("Go", "React") are matched only as written in ``exact``; see the
YAML file's header.

    python -m jobops.postings.skills check              # validate the taxonomy file
    python -m jobops.postings.skills extract FILE      # skills found in a text file
    python -m jobops.postings.skills backfill          # re-extract stored postings
"""

from __future__ import annotations

import argparse
import logging
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Posting

log = logging.getLogger(__name__)

Area = Literal["software", "devops", "automation", "ai", "data", "shared"]
AREAS: tuple[Area, ...] = ("software", "devops", "automation", "ai", "data", "shared")

#: What the skill search shows beside a name.
Category = Literal[
    "AI", "API", "Business app", "CI/CD", "Cloud", "Data engineering", "Database", "Framework",
    "Infrastructure as code", "Language", "Messaging", "Monitoring", "Networking",
    "Operating system", "Orchestration", "Practice", "Reporting", "Security", "Testing",
]  # fmt: skip

#: A skill starts and ends at a word edge. "+", "#" and "." are part of names (C++, C#,
#: .NET, Node.js), so they count as word characters, except a trailing full stop.
_BEFORE = r"(?<![\w+#.])"
_AFTER = r"(?![\w+#]|\.\w)"
#: An exact spelling counts only before punctuation or the end ("Python, Go."), never
#: before another word ("Go-To-Market", "Go Far"): those are ordinary English.
_NOT_A_SENTENCE = r"(?!\s*[-\w])"
#: A ``listed`` spelling counts only as an item of a list. Before it: a line start (but not
#: the heading "C. Duties"), a separator or a word such as "and". After it: a separator,
#: "and", "or" or the line's end.
_IN_LIST = (
    r"(?:^(?!\w\.\s)|(?<=[,/(;:|])|(?<=[,/(;:|\-\u2022]\s)"
    r"|(?<=\b(?:or|in)\s)|(?<=\band\s)|(?<=\bwith\s))"
)
_LIST_GOES_ON = r"(?=[^\S\n]*(?:[,/;)]|\.(?:\s|$)|$|(?:and|or)\b))"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Skill(_Strict):
    name: str = Field(min_length=1)
    area: Area
    category: Category
    scored: bool = True  # False: for the skill search only
    aliases: tuple[str, ...] = ()
    exact: tuple[str, ...] = ()
    cased: tuple[str, ...] = ()  # search only
    listed: tuple[str, ...] = ()  # search only

    @field_validator("name", "aliases", "exact", "cased", "listed", mode="after")
    @classmethod
    def _tidy(cls, value: str | tuple[str, ...]) -> str | tuple[str, ...]:
        if isinstance(value, str):
            return " ".join(value.split())
        return tuple(" ".join(v.split()) for v in value if v.strip())

    @property
    def spellings(self) -> tuple[str, ...]:
        """Case-insensitive spellings: the name (unless its case matters) and aliases."""
        name = () if self.name in (*self.exact, *self.cased, *self.listed) else (self.name,)
        return (*name, *self.aliases)

    @property
    def all_spellings(self) -> frozenset[str]:
        """Every way to write it, in lower case."""
        ways = (self.name, *self.aliases, *self.exact, *self.cased, *self.listed)
        return frozenset(way.casefold() for way in ways)

    def starts_with(self, text: str) -> bool:
        """Whether the name or a spelling starts with the text, in any case."""
        return any(s.startswith(_squash(text).casefold()) for s in self.all_spellings)


class Taxonomy(_Strict):
    skills: tuple[Skill, ...] = Field(min_length=1)


class TaxonomyError(ValueError):
    """The taxonomy file cannot be used."""


def default_path() -> Path:
    return Path(str(resources.files("jobops") / "data" / "skills.yaml"))


@dataclass(frozen=True)
class SkillIndex:
    """A loaded taxonomy, ready to search text and map names."""

    skills: tuple[Skill, ...]  # the scored ones
    search_only: tuple[Skill, ...]
    _by_spelling: dict[str, str]  # lower-case spelling -> canonical name
    _by_exact: dict[str, str]  # exact spelling -> canonical name
    _pattern: re.Pattern[str]  # case-insensitive spellings
    _exact_pattern: re.Pattern[str] | None
    _search: tuple[tuple[re.Pattern[str], dict[str, str]], ...]  # with lower-case spellings

    @classmethod
    def parse(cls, text: str) -> SkillIndex:
        try:
            data = yaml.safe_load(text)
            taxonomy = Taxonomy.model_validate(data)
        except (yaml.YAMLError, ValidationError) as err:
            raise TaxonomyError(f"skills taxonomy is invalid: {err}") from err
        scored = tuple(s for s in taxonomy.skills if s.scored)
        extra = tuple(s for s in taxonomy.skills if not s.scored)
        # A search-only skill may share a spelling with a scored one, but not its name.
        _refuse_repeats([{s.name, *s.spellings, *s.exact} for s in scored])
        _refuse_repeats([{s.name, *s.spellings, *s.exact, *s.cased, *s.listed} for s in extra])
        _refuse_repeats([{s.name} for s in taxonomy.skills])
        by_spelling = {sp.casefold(): s.name for s in scored for sp in s.spellings}
        by_exact = {sp: s.name for s in scored for sp in s.exact}
        ways = (
            ({sp: s.name for s in extra for sp in s.spellings}, re.IGNORECASE, _BEFORE, _AFTER),
            ({sp: s.name for s in extra for sp in s.exact}, 0, _BEFORE, _AFTER + _NOT_A_SENTENCE),
            ({sp: s.name for s in taxonomy.skills for sp in s.cased}, 0, _BEFORE, _AFTER),
            (
                {sp: s.name for s in taxonomy.skills for sp in s.listed},
                re.MULTILINE,
                _IN_LIST,
                _LIST_GOES_ON,
            ),
        )
        return cls(
            skills=scored,
            search_only=extra,
            _by_spelling=by_spelling,
            _by_exact=by_exact,
            _pattern=_compile(by_spelling, re.IGNORECASE),
            _exact_pattern=(
                _compile(by_exact, 0, after=_AFTER + _NOT_A_SENTENCE) if by_exact else None
            ),
            _search=tuple(
                (_compile(names, flags, before, after), {k.casefold(): v for k, v in names.items()})
                for names, flags, before, after in ways
                if names
            ),
        )

    @property
    def names(self) -> frozenset[str]:
        return frozenset(s.name for s in self.skills)

    def extract(self, *texts: str | None) -> tuple[str, ...]:
        """Canonical names of every skill the texts mention, sorted."""
        found: set[str] = set()
        for text in texts:
            if not text:
                continue
            for m in self._pattern.finditer(text):
                found.add(self._by_spelling[_squash(m.group(0)).casefold()])
            if self._exact_pattern:
                for m in self._exact_pattern.finditer(text):
                    found.add(self._by_exact[_squash(m.group(0))])
        return tuple(sorted(found, key=str.casefold))

    def search(self, *texts: str | None) -> tuple[str, ...]:
        """``extract`` and the search-only skills: what a job can be searched by, sorted."""
        found = set(self.extract(*texts))
        for text in filter(None, texts):
            for pattern, names in self._search:
                found.update(names[_squash(m[0]).casefold()] for m in pattern.finditer(text))
        return tuple(sorted(found, key=str.casefold))

    def find(self, text: str) -> Skill | None:
        """The skill a person means by a name or any spelling, for the search.

        Where a spelling is shared, the search-only skill wins: "eks" is Amazon EKS.
        """
        key = _squash(text).casefold()
        everything = (*self.search_only, *self.skills)
        return next((s for s in everything if s.name.casefold() == key), None) or next(
            (s for s in everything if key in s.all_spellings), None
        )

    def containing(self, text: str) -> tuple[Skill, ...]:
        """Skills with a name or spelling that contains the text."""
        key = _squash(text).casefold()
        return tuple(
            s
            for s in (*self.skills, *self.search_only)
            if key and any(key in spelling for spelling in s.all_spellings)
        )

    def canonical(self, name: str) -> str | None:
        """The canonical name for any spelling, or None when the taxonomy lacks it."""
        squashed = _squash(name)
        return self._by_spelling.get(squashed.casefold()) or self._by_exact.get(squashed)


def _squash(text: str) -> str:
    return " ".join(text.split())


def _refuse_repeats(skills: Iterable[set[str]]) -> None:
    seen = Counter(sp for skill in skills for sp in {s.casefold() for s in skill})
    if dupes := sorted(s for s, n in seen.items() if n > 1):
        raise TaxonomyError(f"skills taxonomy repeats a name or alias: {', '.join(dupes)}")


def _compile(
    spellings: Iterable[str], flags: int, before: str = _BEFORE, after: str = _AFTER
) -> re.Pattern[str]:
    """One alternation, longest spelling first; spaces match any run of spaces."""
    parts = [
        r"\s+".join(re.escape(word) for word in s.split(" "))
        for s in sorted(spellings, key=len, reverse=True)
    ]
    return re.compile(f"{before}(?:{'|'.join(parts)}){after}", flags)


@cache
def default_index() -> SkillIndex:
    return SkillIndex.parse(default_path().read_text(encoding="utf-8"))


def extract_skills(*texts: str | None) -> tuple[str, ...]:
    """Skills the texts mention, by canonical name (see ``SkillIndex.extract``)."""
    return default_index().extract(*texts)


def search_skills(*texts: str | None) -> tuple[str, ...]:
    """Every skill a job can be searched by (see ``SkillIndex.search``)."""
    return default_index().search(*texts)


def canonical_skill(name: str) -> str | None:
    """``"k8s"`` -> ``"Kubernetes"``; None for a skill the taxonomy does not know."""
    return default_index().canonical(name)


@dataclass(frozen=True)
class SkillMatch:
    matched: tuple[str, ...]  # wanted by the posting, present in the bank
    missing: tuple[str, ...]  # wanted by the posting, not in the bank

    @property
    def ratio(self) -> float:
        """Share of the posting's skills the bank covers; 0 when the posting names none."""
        wanted = len(self.matched) + len(self.missing)
        return len(self.matched) / wanted if wanted else 0.0


def match_skills(posting_skills: Iterable[str], bank_skills: Iterable[str]) -> SkillMatch:
    """Compare canonical posting skills with bank skills written any way the taxonomy knows.

    A bank skill the taxonomy does not know still matches a posting skill with the same
    name, ignoring case.
    """
    have = {(canonical_skill(s) or s).casefold() for s in bank_skills}
    wanted = sorted(set(posting_skills), key=str.casefold)
    return SkillMatch(
        matched=tuple(s for s in wanted if s.casefold() in have),
        missing=tuple(s for s in wanted if s.casefold() not in have),
    )


def backfill(engine: Engine) -> int:
    """Re-extract skills for every stored posting; return how many changed."""
    index = default_index()
    with Session(engine) as s:
        rows = s.execute(
            select(Posting.id, Posting.title, Posting.description_text, Posting.skills)
        )
        changed = [
            (pid, list(new))
            for pid, title, text, old in rows.all()
            if list(new := index.extract(title, text)) != list(old)
        ]
        for pid, skills in changed:
            s.execute(update(Posting).where(Posting.id == pid).values(skills=skills))
        s.commit()
    log.info("skills backfill: %d postings changed", len(changed))
    return len(changed)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.postings.skills", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="validate the taxonomy file")
    ex = sub.add_parser("extract", help="print the skills found in a text file")
    ex.add_argument("file", type=Path)
    sub.add_parser("backfill", help="re-extract skills for every stored posting")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    try:
        index = default_index()
    except TaxonomyError as err:
        raise SystemExit(str(err)) from err
    if a.cmd == "check":
        per_area = Counter(s.area for s in index.skills)
        print(
            f"skills taxonomy OK: {len(index.skills)} skills, "
            f"{len(index.search_only)} more for the search"
        )
        print("  " + ", ".join(f"{area} {per_area[area]}" for area in AREAS))
    elif a.cmd == "extract":
        print("\n".join(index.extract(a.file.read_text(encoding="utf-8"))) or "(none)")
    else:
        from jobops.db import make_engine

        engine = make_engine()
        try:
            print(f"updated skills on {backfill(engine)} postings")
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
