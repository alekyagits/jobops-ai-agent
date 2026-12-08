"""Experience-range parser (JOB-30).

Turns the many ways postings write experience into a ``(min, max)`` range in years:
"2-4 yrs", "3 to 5 years", "5+ years", "minimum 3 years", "at least 2 years",
"up to 3 years", "6 months", "fresher".

A posting usually states several numbers: an overall requirement plus narrower ones
("8+ years of software development, with at least 5 years on web apps"). The overall
requirement is the strictest, so the parser keeps the candidate with the **highest
minimum**. Mentions that are not about the candidate's experience ("founded 20 years
ago", "grown 4x in the last 1 year", "a 2-year contract") are skipped.

``parse_experience`` never raises: anything it cannot read gives ``UNKNOWN``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}  # fmt: skip
MAX_MIN_YEARS = 25.0  # a minimum above this is not a real requirement
MAX_MAX_YEARS = 30.0

_NUM = r"(?:\d{1,2}(?:\.\d)?|" + "|".join(WORDS) + r")"
_DASH = r"(?:-|\u2013|\u2014|to)"  # hyphen, en dash, em dash (re reads \u escapes)
_YEARS = r"(?:years?|yrs?)\b(?:'s?)?"
_MONTHS = r"months?\b"

CANDIDATE = re.compile(
    rf"""
    (?P<upto>(?:up\s*to|upto|less\s+than|under|max(?:imum)?(?:\s+of)?)\s+)?
    (?P<atleast>(?:minimum(?:\s+of)?|min\.?|at\s*least|more\s+than|over)\s+)?
    (?:
        (?P<lo>{_NUM})\s*{_DASH}\s*(?P<hi>{_NUM})\s*\+?\s*(?P<range_unit>{_YEARS}|{_MONTHS})
      | (?P<plus>{_NUM})\s*\+\s*(?P<plus_unit>{_YEARS}|{_MONTHS})
      | (?P<one>{_NUM})\s*(?P<one_unit>{_YEARS}|{_MONTHS})(?:\s*\+|\s+plus\b)?
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)
UNIT = re.compile(r"\b(?:years?|yrs?|months?)\b", re.IGNORECASE)
FRESHER = re.compile(
    r"\b(?:freshers?|new\s+grad(?:uate)?s?|entry[\s-]+level"
    r"|no\s+(?:prior\s+)?experience\s+(?:is\s+)?(?:required|needed|necessary))\b",
    re.IGNORECASE,
)
#: Words near a match that show it is not about the candidate's experience.
NOT_EXPERIENCE = re.compile(
    r"""\b(?:ago|old|of\s+age|founded|since|history|anniversary|last|past|next|every|
        warranty|guarantee|contract|tenure|probation|notice|term|per\s+year|a\s+year|
        annually|in\s+business|lifetime|roadmap|vesting|vest|cliff|runway)\b""",
    re.IGNORECASE | re.VERBOSE,
)
#: Months only count when the sentence is clearly about experience.
EXPERIENCE_WORD = re.compile(r"\bexp(?:erience|\.)?\b|\binternship\b", re.IGNORECASE)


@dataclass(frozen=True)
class ExperienceRange:
    """Years of experience asked for. ``None`` means not stated."""

    min: float | None = None
    max: float | None = None

    @property
    def known(self) -> bool:
        return self.min is not None or self.max is not None


UNKNOWN = ExperienceRange()


def parse_experience(*texts: str | None) -> ExperienceRange:
    """Best experience range across the given texts (e.g. title, then description)."""
    try:
        candidates = [c for text in texts if text for c in _candidates(text)]
    except Exception:  # the contract is "never an error": log it, report unknown
        log.exception("experience parser failed")
        return UNKNOWN
    if not candidates:
        return UNKNOWN
    return max(candidates, key=lambda r: (r.min or 0.0, r.max is not None))


def _candidates(text: str) -> list[ExperienceRange]:
    found: list[ExperienceRange] = []
    for line in text.splitlines():
        # CANDIDATE is costly to try at every position; a line without a unit has none.
        if not UNIT.search(line):
            if FRESHER.search(line):
                found.append(ExperienceRange(0.0, 0.0))
            continue
        for match in CANDIDATE.finditer(line):
            rng = _from_match(match, line)
            if rng is not None:
                found.append(rng)
        if FRESHER.search(line):
            found.append(ExperienceRange(0.0, 0.0))
    return found


def _from_match(match: re.Match[str], line: str) -> ExperienceRange | None:
    before = line[max(0, match.start() - 30) : match.start()]
    after = line[match.end() : match.end() + 25]
    if NOT_EXPERIENCE.search(before + " " + after) or after.lstrip().startswith(("-old", "old")):
        return None
    if before.rstrip().endswith(("$", "₹", "#", "Rs", "Rs.")):
        return None

    unit = match.group("range_unit") or match.group("plus_unit") or match.group("one_unit")
    in_months = unit.lower().startswith("month")
    if in_months and not EXPERIENCE_WORD.search(line):
        return None
    scale = 1 / 12 if in_months else 1.0

    if match.group("lo"):
        lo, hi = _num(match.group("lo")) * scale, _num(match.group("hi")) * scale
        if hi < lo:
            return None
        rng = ExperienceRange(lo, hi)
    elif match.group("plus"):
        rng = ExperienceRange(_num(match.group("plus")) * scale, None)
    else:
        n = _num(match.group("one")) * scale
        rng = ExperienceRange(0.0, n) if match.group("upto") else ExperienceRange(n, None)

    if (rng.min or 0) > MAX_MIN_YEARS or (rng.max or 0) > MAX_MAX_YEARS:
        return None
    return ExperienceRange(_round(rng.min), _round(rng.max))


def _num(token: str) -> float:
    token = token.lower()
    return float(WORDS[token]) if token in WORDS else float(token)


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)
