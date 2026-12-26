"""Who may take a US job, from the posting's own words (JOB-113).

"US citizens only", "a security clearance is required" or "no visa sponsorship" can rule a
person out before anyone reads the resume. ``find_rules`` finds such a requirement and keeps
the sentence it comes from, so the person can judge it.

Most sentences with these words are something else: equal opportunity statements, executive
sponsors, a clearance that is only "a plus". So a sentence counts only when it also asks for
something. The text is only searched, never followed. ``find_rules`` never raises.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from jobops.db.models import Posting
from jobops.regions import regions_of

#: What each rule is called for the person, the strictest first.
LABELS = {
    "citizen": "US citizens only",
    "us_person": "US citizens or green card only",
    "clearance": "Security clearance",
    "no_sponsorship": "No visa sponsorship",
    "authorized": "US work authorization needed",
}
#: The rules that someone who needs a visa cannot meet.
CLOSED_TO_VISAS = frozenset(LABELS) - {"authorized"}
LONGEST_QUOTE = 240


def _any(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE | re.VERBOSE)


_US = r"(?:US|USA|United\s+States)"
#: Quick: most lines have none of these.
WORDS = _any(
    r"citizen|S\.?\s+person|resident|green\s+card|clearance|sponsor|authori[sz]|\bto\s+work\s+in"
)
NOT_A_RULE = _any(
    r"""without\s+regard|regardless|discriminat|equal\s+(?:employment\s+)?opportunit|protected\s+by
    |basis\s+of|considered\s+for\s+employment\s+without"""
)
OPTIONAL = _any(
    r"""\bprefer|\bplus\b|\bbonus\b|nice[\s-]to[\s-]have|beneficial|desir(?:ed|able)|encouraged
    |not\s+(?:a\s+)?(?:strictly\s+)?(?:required|necessary|needed|requirement)
    |\b(?:may|might)\b|\bsome\s+(?:\w+\s+){0,2}(?:roles|positions|portfolios)|\bno\s+(?:\w+\s+){0,2}clearance"""
)
#: A bracket that weakens the sentence around it; what other brackets say is a detail.
WEAKENS = _any(r"not\s+(?:required|necessary)|only\s+some")
ASKS = _any(
    r"""\bmust\b|\brequire[sd]?\b|\bis\s+a\s+requirement|\bonly\b|\brestricted\b|\blimited\s+to\b
    |\bneeds?\b|\bdue\s+to\b|\bqualified\b|\bverification\b|\bcondition\s+of
    |\brequirement\s+for\b|^US\s+citizen"""
)
CITIZEN = _any(rf"\b{_US}\s+citizen(?:s|ship)?\b|\bcitizen(?:s|ship)?\s+of\s+the\s+{_US}\b")
PERSON = _any(
    rf"\b{_US}\s+persons?\b|\b(?:lawful\s+)?permanent\s+residen|\bgreen\s+card|\brefugee|\basylee|\bcitizen,\s+national"
)
CLEARANCE = _any(
    r"""\b(?:security|secret|TS|SCI|poly|polygraph|government|\(TS\))\s+clearance\b(?!-related|\s+standards)"""
)
HOLDS = _any(r"\bactive\b|\bcurrent\b|\bholds?\b|\beligib|\bobtain\b|\bmaintain\b")
_NOT = (
    r"(?:\bnot\b|n['\u2019]t\b|\bunable\b|\bcannot\b|\bwithout\b|\bno\b|\bnever\b|\bineligible\b)"
)
_SPONSOR = r"\bsponsor(?:ship|ing|s)?\b"
REFUSES = _any(
    rf"""{_NOT}[^.]{{0,80}}{_SPONSOR}
    |{_SPONSOR}[^.]{{0,40}}(?:{_NOT}|\bunavailable\b)"""
)
ABOUT_WORK = _any(
    r"""\bvisas?\b|\bemploy(?:er|ment)\b|\bimmigra|\bwork\s+(?:authori|permit)|authori[sz]ed\s+to\s+work
    |\bH-?1B\b|\b(?:applicants?|candidates?)\b|\bthis\s+(?:role|position|job)\b|\bat\s+this\s+time\b
    |\bcompany\s+sponsorship"""
)
#: "We cannot sponsor every role" is no refusal; the others are other kinds of sponsors.
OTHER_SPONSOR = _any(
    r"\bevery\b|\bexport\b|\bexec|\bevents?\b|\bmarketing\b|\bstakeholder|\bfiscal\b|\bresearch\b"
)
AUTHORIZED = _any(
    rf"""\bauthori[sz]ed\s+to\s+(?:work|be\s+(?:\w+\s+)?employed)\s+(?:\w+\s+){{0,3}}?in\s+the\s+{_US}\b
    |\bauthori[sz]ation\s+(?:to\s+work\s+)?in\s+the\s+{_US}\b
    |\b(?:eligible|eligibility)\s+to\s+work\s+in\s+the\s+{_US}\b"""
)


@dataclass(frozen=True)
class Rule:
    name: str
    quote: str  # the posting's own sentence

    @property
    def label(self) -> str:
        return LABELS[self.name]


def _sentences(text: str) -> Iterable[str]:
    text = "\n".join(line for line in text.splitlines() if WORDS.search(line))
    text = re.sub(r"\bU\.\s?S\.(?:\s?A\.?)?(?!\w)", "US", text)
    text = re.sub(r"\b(e\.g|i\.e)\.", lambda m: m[1].replace(".", ""), text, flags=re.IGNORECASE)
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", text):
        yield " ".join(sentence.split()).lstrip("-*\u2022\u00b7 ")


def _rule_of(sentence: str) -> list[str]:
    if NOT_A_RULE.search(sentence):
        return []
    found: list[str] = []
    if (
        REFUSES.search(sentence)
        and ABOUT_WORK.search(sentence)
        and not OTHER_SPONSOR.search(sentence)
    ):
        found.append("no_sponsorship")
    plain = re.sub(
        r"\s*\(([^()]*)\)?", lambda m: m[0] if WEAKENS.search(m[1]) else "", sentence
    ).strip()
    if OPTIONAL.search(plain):
        return found
    # A short line in a list of requirements asks for what it names
    asks = ASKS.search(plain) is not None or len(plain.split()) <= 6
    if asks and PERSON.search(plain):
        found.append("us_person")
    elif asks and CITIZEN.search(plain):
        found.append("citizen")
    if CLEARANCE.search(plain) and (ASKS.search(plain) or HOLDS.search(plain)):
        found.append("clearance")
    if AUTHORIZED.search(plain) and (asks or AUTHORIZED.search(" ".join(plain.split()[:12]))):
        found.append("authorized")
    return found


def find_rules(text: str | None) -> tuple[Rule, ...]:
    """What the posting asks for, the strictest first, each with the first sentence that says it."""
    quotes: dict[str, str] = {}
    for sentence in _sentences(text or ""):
        if WORDS.search(sentence):
            for name in _rule_of(sentence):
                quotes.setdefault(name, sentence)
    if len(quotes) > 1:  # the others say more
        quotes.pop("authorized", None)
    if "citizen" in quotes:
        quotes.pop("us_person", None)
    return tuple(Rule(name, _short(quotes[name])) for name in LABELS if name in quotes)


def _short(quote: str) -> str:
    return (
        quote if len(quote) <= LONGEST_QUOTE else quote[:LONGEST_QUOTE].rsplit(" ", 1)[0] + " ..."
    )


def job_rules(
    locations: Iterable[str], text: str | None, regions: Collection[str]
) -> tuple[Rule, ...]:
    """The rules of a job for a person who looks for work in these regions. Only US jobs have
    any, and not for someone who can take the same job in another country."""
    return find_rules(text) if only_in_the_us(locations, regions) else ()


def only_in_the_us(locations: Iterable[str], regions: Collection[str]) -> bool:
    return [r.name for r in regions_of(locations) if r.name in regions] == ["us"]


def closed_to_visas(rules: Iterable[Rule]) -> bool:
    return any(rule.name in CLOSED_TO_VISAS for rule in rules)


def rules_of_jobs(
    engine: Engine, regions: Collection[str], posting_ids: Collection[int]
) -> dict[int, tuple[Rule, ...]]:
    """``job_rules`` for the jobs of a page."""
    if "us" not in regions:
        return {}
    with Session(engine) as s:
        rows = s.execute(
            select(Posting.id, Posting.locations, Posting.description_text).where(
                Posting.id.in_(posting_ids)
            )
        )
        return {key: job_rules(places, text, regions) for key, places, text in rows}
