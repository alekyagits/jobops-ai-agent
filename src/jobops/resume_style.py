"""How a resume looks in a country (JOB-112, JOB-141).

The page size, layout, contact line and spelling follow the country the person was looking at
when they asked for the resume. Without that choice they follow the job, not the person: a
resume for a job in the United States is on Letter paper, one for India on A4. Everything here
happens when the PDF is made, by fixed rules. The saved resume stays as it was written, and no
number, skill, employer or date is touched. "Jan 2025" is how both countries write a month.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from jobops.postings.area import own_regions
from jobops.postings.us_places import STATES
from jobops.regions import REGIONS, regions_of


@dataclass(frozen=True)
class Style:
    paper: str = "a4"  # as Typst names it
    #: City and state only, US phone numbers and spelling, and no notice period or personal
    #: details such as a date of birth.
    american: bool = False
    #: The layout of a role-tailored resume, in jobops.data
    template: str = "role_resume.typ"
    #: What people call it
    label: str = "Indian format"

    def location(self, text: str) -> str:
        return city_and_state(text) if self.american else text

    def phone(self, text: str, location: str = "") -> str:
        return us_phone(text, location) if self.american else text

    def notice(self, text: str) -> str:
        return "" if self.american else text

    def text(self, text: str) -> str:
        return american(text) if self.american else text

    def lines(self, lines: Iterable[str]) -> tuple[str, ...]:
        if not self.american:
            return tuple(lines)
        return tuple(american(line) for line in lines if not PERSONAL.match(line))

    def keeps(self, label: str) -> bool:
        """Whether a group with this label belongs on the page."""
        return not (self.american and PERSONAL.match(f"{label}:"))


A4 = Style()
STYLES = {"india": A4, "us": Style("us-letter", True, "role_resume_us.typ", "US format")}


def format_region(job: Iterable[str], person: Iterable[Mapping[str, Any]]) -> str:
    """The country a resume is for, from the job's location labels. A job in several countries,
    or in none that is known ("Remote, Anywhere"), takes the person's own country, from their
    profile's places."""
    theirs = [region.name for region in regions_of(job)]
    own = own_regions(person)
    both = [name for name in own if name in theirs]
    return (both or theirs or list(own) or ["india"])[0]


def style_for(
    job: Iterable[str], person: Iterable[Mapping[str, Any]], region: str | None = None
) -> Style:
    """The style of a chosen country, or else the one ``format_region`` finds."""
    return STYLES[region if region in STYLES else format_region(job, person)]


# --- contact line -----------------------------------------------------------------------

COUNTRY = {"united states", "united states of america", "usa", "us", "u.s.", "u.s.a."}
ZIP = re.compile(r"\s*\b\d{5}(?:-\d{4})?$")
STATE_NAMES = {x.casefold() for pair in STATES.items() for x in pair}


def city_and_state(text: str) -> str:
    """``12 Main St, Austin, TX 78701, USA`` -> ``Austin, TX``. An address abroad keeps its
    country, since the reader has to know, but not its street or postal code."""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if len(parts) > 1 and parts[-1].casefold() in COUNTRY:
        parts.pop()
    if parts:
        parts[-1] = ZIP.sub("", parts[-1])
    parts = [p for p in parts if p]
    if parts and parts[-1].casefold() in STATE_NAMES:
        return ", ".join(parts[-2:])
    return ", ".join([p for p in parts if not re.search(r"\d", p)][-3:])


PHONE = re.compile(r"(?:\+?1[\s.-]*)?\(?([2-9]\d\d)\)?[\s.-]*([2-9]\d\d)[\s.-]*(\d{4})")


def us_phone(text: str, location: str = "") -> str:
    """``+1 512-555-0100`` -> ``(512) 555-0100``. A number from another country keeps its form
    and code; ten digits without a code count as American unless the person lives abroad."""
    found = PHONE.fullmatch(text.strip())
    if found is None:
        return text
    abroad = any(r.name != "us" and location.endswith(r.country) for r in REGIONS.values())
    if abroad and not re.match(r"\+?1", text.strip()):
        return text
    return "({}) {}-{}".format(*found.groups())


# --- text -------------------------------------------------------------------------------

#: A line or group that states what US employers must not ask about.
PERSONAL = re.compile(
    r"\W*(?:date of birth|birth ?date|d\.?o\.?b\.?|age|gender|sex|marital status|nationality|"
    r"religion|caste|father'?s name|mother'?s name|spouse'?s name|passport(?: no\.?| number)?|"
    r"photo(?:graph)?|personal details)\s*[:\u2013\u2014-]",
    re.IGNORECASE,
)

_IZE = (
    "author|categor|central|container|custom|decentral|digit|emphas|final|general|global|"
    "harmon|initial|local|material|maxim|minim|modern|monet|normal|optim|organ|parallel|"
    "parameter|prior|random|real|recogn|reorgan|serial|special|stabil|standard|summar|"
    "synchron|token|util|virtual|visual"
)
_WORDS = {
    "analyse": "analyze", "analysed": "analyzed", "analyser": "analyzer",
    "analysing": "analyzing", "behaviour": "behavior", "behaviours": "behaviors",
    "behavioural": "behavioral", "cancelled": "canceled", "cancelling": "canceling",
    "catalogue": "catalog", "catalogued": "cataloged", "catalogues": "catalogs",
    "centre": "center", "centred": "centered", "centres": "centers", "colour": "color",
    "coloured": "colored", "colours": "colors", "defence": "defense", "favour": "favor",
    "favoured": "favored", "favourite": "favorite", "fulfil": "fulfill", "fulfils": "fulfills",
    "judgement": "judgment", "labelled": "labeled", "labelling": "labeling",
    "licence": "license", "licences": "licenses", "modelled": "modeled",
    "modelling": "modeling", "practise": "practice", "practised": "practiced",
    "programme": "program", "programmes": "programs", "signalling": "signaling",
    "travelled": "traveled", "travelling": "traveling",
}  # fmt: skip
#: Whole words only: not a part of a file name, an address or an identifier.
_BRITISH = re.compile(
    rf"(?<![\w/.@])(?:(?P<stem>{_IZE})is(?P<end>e[ds]?|ers?|ing|ations?|able)|"
    rf"(?P<word>{'|'.join(sorted(_WORDS, key=len, reverse=True))}))(?![\w/@]|\.\w)",
    re.IGNORECASE,
)


def american(text: str) -> str:
    """American spelling for the words in the lists above. A capitalized word inside a
    sentence is left alone: it is likely a name, such as "Example Research Centre"."""

    def respell(match: re.Match[str]) -> str:
        old = match.group()
        starts = not text[: match.start()].strip() or text[: match.start()].rstrip()[-1] in ".:!?"
        if not (old.islower() or (starts and old.istitle())):
            return old
        if match["stem"]:
            return f"{match['stem']}iz{match['end']}"
        new = _WORDS[old.lower()]
        return new.capitalize() if old.istitle() else new

    return _BRITISH.sub(respell, text)
