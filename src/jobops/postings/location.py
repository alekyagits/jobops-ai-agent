"""Location and work-mode parser (JOB-31).

Sources write places in many ways: "Bangalore, IND", "Bengaluru, Karnataka, India",
"IN-Bangalore-MSO", "Hybrid in Bengaluru, India", "Remote - India", "US-Remote",
"Remote". ``parse_location`` turns them into canonical labels and one work mode:

* Indian cities get one spelling: Bangalore, Bengalru and "Bangalore East" become
  ``Bengaluru, India``; Secunderabad becomes ``Hyderabad, India``.
* Remote places say where the remote work is allowed: ``Remote, India``,
  ``Remote, Anywhere`` (no country given, or "worldwide"), ``Remote, APAC``, or the
  place the source named (``Remote, United States``).
* Other places are kept as written, with spaces tidied. Only India is canonicalised:
  that is where the profiles look (Hyderabad, Bangalore, remote India).

Work mode comes from the source's own flag when it has one (Lever, Ashby), then from
words in the location ("Hybrid in ...", "Onsite in ...", "Remote - ..."), then from clear
phrases in the description ("this is a hybrid role"). Otherwise it stays ``unknown``.

``parse_location`` never raises: anything it cannot read gives no places and
``unknown``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

log = logging.getLogger(__name__)

WorkMode = Literal["onsite", "hybrid", "remote", "unknown"]
WORK_MODES: tuple[WorkMode, ...] = ("onsite", "hybrid", "remote", "unknown")
RemoteScope = Literal["india", "anywhere", "apac", "elsewhere"]

#: Canonical Indian city -> spellings seen in postings (regex fragments).
CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "Bengaluru": ("bengaluru", "bangalore", "bengalru", "bengalore", "blr"),
    "Hyderabad": ("hyderabad", "secunderabad", "hyd", r"hitec\s*city", "gachibowli"),
    "Mumbai": ("mumbai", "bombay", "thane"),
    "Delhi": (r"new\s+delhi", "delhi"),
    "Gurugram": ("gurugram", "gurgaon"),
    "Noida": ("noida",),
    "Pune": ("pune",),
    "Chennai": ("chennai", "madras"),
    "Kolkata": ("kolkata", "calcutta"),
    "Ahmedabad": ("ahmedabad",),
    "Mohali": ("mohali",),
    "Chandigarh": ("chandigarh",),
    "Jaipur": ("jaipur",),
    "Kochi": ("kochi", "cochin"),
    "Thiruvananthapuram": ("thiruvananthapuram", "trivandrum"),
    "Coimbatore": ("coimbatore",),
    "Indore": ("indore",),
}
STATES = (
    "karnataka", "telangana", "maharashtra", "haryana", "uttar pradesh", "tamil nadu",
    "west bengal", "gujarat", "kerala", "punjab", "rajasthan", "madhya pradesh",
    "andhra pradesh",
)  # fmt: skip

_CITIES = [
    (city, re.compile(r"(?<![a-z])(?:" + "|".join(aliases) + r")(?![a-z])", re.I))
    for city, aliases in CITY_ALIASES.items()
]


def canonical_city(name: str) -> str | None:
    """The canonical spelling when ``name`` is just an Indian city alias, else None.

    "Bangalore" and "bengaluru" give "Bengaluru"; "Secunderabad" gives "Hyderabad".
    """
    text = " ".join(name.split())
    for city, pattern in _CITIES:
        match = pattern.search(text)
        if match and match.group(0) == text:
            return city
    return None


#: "India", "IND" or an "IN-" prefix (upper case only), or an Indian state. "Indiana"
#: never matches: ``\bindia\b`` needs a word boundary after the "a".
INDIA = re.compile(r"\bindia\b|(?-i:\bIND\b|^IN(?=[\s,-]))|\b(?:" + "|".join(STATES) + r")\b", re.I)
REMOTE = re.compile(r"\b(?:remote|work\s+from\s+home|wfh|distributed)\b", re.I)
HYBRID = re.compile(r"\bhybrid\b", re.I)
ONSITE = re.compile(r"\b(?:on-?site|in-?office|office-based|work\s+from\s+office|wfo)\b", re.I)
ANYWHERE = re.compile(r"\b(?:anywhere|worldwide|global(?:ly)?)\b", re.I)
APAC = re.compile(r"\b(?:apac|apj|asia(?:\s*pacific)?|south\s+asia)\b", re.I)
#: Words removed from a remote place; what is left names where the work is allowed.
REMOTE_WORDS = re.compile(
    r"(?:\b(?:fully|100%)\s+)?\b(?:remote|work\s+from\s+home|wfh|distributed|hybrid|"
    r"in\s+the|in|based|only|first|friendly|ok|opportunity|position|role)\b",
    re.I,
)
REMOTE_SEP = re.compile(r"[()\[\]/|,;:]|\s-\s|-")
US = re.compile(r"^(?:US|USA|U\.S\.A?\.?)$", re.I)

#: Description phrases that state the work arrangement outright.
DESC_HYBRID = re.compile(
    r"\b(?:this\s+(?:is\s+a|role\s+is)\s+(?:a\s+)?hybrid"
    r"|hybrid\s+(?:role|position|schedule|work(?:ing)?\s+(?:model|arrangement|environment))"
    r"|\d\s+days?\s+(?:a|per)\s+week\s+(?:in|from)\s+(?:the\s+|our\s+)?office)\b",
    re.I,
)
DESC_REMOTE = re.compile(
    r"\b(?:(?:fully|100%)\s+remote|remote[\s-]first"
    r"|this\s+(?:is\s+a|role\s+is)\s+(?:a\s+)?(?:fully\s+)?remote)\b",
    re.I,
)
DESC_ONSITE = re.compile(
    r"\b(?:this\s+(?:is\s+an?|role\s+is)\s+(?:an?\s+)?(?:on-?site|in-?office)"
    r"|(?:fully|100%)\s+(?:on-?site|in-?office)"
    r"|work\s+from\s+(?:the\s+)?office\s+(?:all|five|5)\s+days"
    r"|on-?site\s+(?:role|position))\b",
    re.I,
)
DESC_MODES: tuple[tuple[WorkMode, re.Pattern[str]], ...] = (
    ("hybrid", DESC_HYBRID),
    ("remote", DESC_REMOTE),
    ("onsite", DESC_ONSITE),
)
SOURCE_MODES: dict[str, WorkMode] = {
    "onsite": "onsite",
    "on-site": "onsite",
    "office": "onsite",
    "hybrid": "hybrid",
    "remote": "remote",
}


@dataclass(frozen=True)
class Place:
    """One place a posting can be done from."""

    label: str
    city: str | None = None
    in_india: bool = False
    remote: bool = False
    scope: RemoteScope | None = None  # set on remote places only


@dataclass(frozen=True)
class LocationInfo:
    places: tuple[Place, ...] = ()
    work_mode: WorkMode = "unknown"

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(p.label for p in self.places))

    @property
    def cities(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(p.city for p in self.places if p.city))

    @property
    def remote_scope(self) -> RemoteScope | None:
        """Widest remote reach: anywhere, then India, then APAC, then elsewhere."""
        scopes = {p.scope for p in self.places if p.remote}
        for scope in ("anywhere", "india", "apac", "elsewhere"):
            if scope in scopes:
                return scope
        return None


UNKNOWN_LOCATION = LocationInfo()


def parse_location(
    locations: Iterable[str],
    workplace_type: str | None = None,
    description: str | None = None,
) -> LocationInfo:
    """Canonical places and a work mode from a posting's raw location strings."""
    try:
        places: list[Place] = []
        hints: set[WorkMode] = set()
        for raw in locations:
            for part in _split(raw):
                found, hint = _parse_part(part)
                places.extend(found)
                if hint:
                    hints.add(hint)
        mode = _work_mode(places, hints, workplace_type, description)
        places = [_remote_if_mode(p, mode) for p in places]
        return LocationInfo(tuple(dict.fromkeys(places)), mode)
    except Exception:  # the contract is "never an error": log it, report unknown
        log.exception("location parser failed")
        return UNKNOWN_LOCATION


def _split(raw: str) -> list[str]:
    """One string can hold several places: "Bangalore, IND; Hyderabad, IND"."""
    pieces = re.split(r";|\s+\|\s+|\n|,\s*(?=remote\s+in\b)", raw or "", flags=re.I)
    return [p for p in (" ".join(piece.split()) for piece in pieces) if p]


def _parse_part(part: str) -> tuple[list[Place], WorkMode | None]:
    remote = bool(REMOTE.search(part))
    hybrid = bool(HYBRID.search(part))
    hint: WorkMode | None = None
    if remote and not hybrid:
        hint = "remote"
    elif hybrid and not remote:
        hint = "hybrid"
    elif ONSITE.search(part):
        hint = "onsite"

    cities = [city for city, pattern in _CITIES if pattern.search(part)]
    in_india = bool(cities) or bool(INDIA.search(part))
    if remote:
        label, scope = _remote_place(part, in_india)
        return [Place(label, None, in_india, True, scope)], hint
    if cities:
        return [Place(f"{city}, India", city, True) for city in cities], hint
    if in_india:
        return [Place("India", None, True)], hint
    label = _strip_mode_words(part)
    return ([Place(label)] if label else []), hint


def _remote_place(part: str, in_india: bool) -> tuple[str, RemoteScope]:
    if in_india:
        return "Remote, India", "india"
    if ANYWHERE.search(part):
        return "Remote, Anywhere", "anywhere"
    if APAC.search(part):
        return "Remote, APAC", "apac"
    pieces = (" ".join(p.split()) for p in REMOTE_SEP.split(REMOTE_WORDS.sub(" ", part)))
    rest = [("United States" if US.match(p) else p) for p in pieces if p]
    if not rest:
        return "Remote, Anywhere", "anywhere"
    return "Remote, " + ", ".join(dict.fromkeys(rest)), "elsewhere"


def _strip_mode_words(part: str) -> str:
    text = re.sub(r"^(?:hybrid|on-?site|in-?office)\s+(?:in|at)?\s*", "", part, flags=re.I)
    text = re.sub(r"\s*\((?:hybrid|on-?site|in-?office)\)$", "", text, flags=re.I)
    return re.sub(r"\s+,", ",", text).strip(" ,-")


def _work_mode(
    places: list[Place],
    hints: set[WorkMode],
    workplace_type: str | None,
    description: str | None,
) -> WorkMode:
    from_source = SOURCE_MODES.get((workplace_type or "").strip().lower())
    if from_source:
        return from_source
    if hints == {"remote"} and places and all(p.remote for p in places):
        return "remote"
    if "hybrid" in hints:
        return "hybrid"
    if "onsite" in hints:
        return "onsite"
    if description:
        for mode, pattern in DESC_MODES:
            if pattern.search(description):
                return mode
    return "unknown"


def _remote_if_mode(place: Place, mode: WorkMode) -> Place:
    """A remote-flagged posting placed in an Indian city is remote within India."""
    if mode == "remote" and not place.remote and place.in_india:
        return Place("Remote, India", None, True, True, "india")
    return place
