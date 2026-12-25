"""US places in a posting's location (JOB-108): one label for each, however it is written.

"Austin, TX", "Austin, Texas, USA", "US-TX-Austin" and "Austin, US, Texas" all become
``Austin, TX, United States``. A state alone is ``Texas, United States`` and the country
``United States``.

Many short codes mean something else too: CA is Canada, DE Germany, IN India. So a place is
read as American only when the text says so (the country, a state's name, or a city with its
state's code), or when the city alone leaves no doubt (Seattle, but not Dublin or Cambridge).
Whatever is not clear is left to the caller, which keeps it as written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

COUNTRY = "United States"

STATES: dict[str, str] = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}  # fmt: skip
_STATE_NAMES = {name.casefold(): code for code, name in STATES.items()}

#: Cities that are American without a word more, and their state.
CITIES: dict[str, str] = {
    "Atlanta": "GA", "Austin": "TX", "Baltimore": "MD", "Bellevue": "WA", "Boston": "MA",
    "Boulder": "CO", "Brooklyn": "NY", "Charlotte": "NC", "Chicago": "IL", "Cincinnati": "OH",
    "Cleveland": "OH", "Cupertino": "CA", "Dallas": "TX", "Denver": "CO", "Detroit": "MI",
    "Foster City": "CA", "Fremont": "CA", "Houston": "TX", "Indianapolis": "IN",
    "Jersey City": "NJ", "Kansas City": "MO", "Las Vegas": "NV", "Los Angeles": "CA",
    "Menlo Park": "CA", "Miami": "FL", "Milwaukee": "WI", "Minneapolis": "MN",
    "Mountain View": "CA", "Nashville": "TN", "New York": "NY", "Oakland": "CA",
    "Orlando": "FL", "Palo Alto": "CA", "Philadelphia": "PA", "Phoenix": "AZ",
    "Pittsburgh": "PA", "Plano": "TX", "Raleigh": "NC", "Redmond": "WA", "Redwood City": "CA",
    "Sacramento": "CA", "Salt Lake City": "UT", "San Antonio": "TX", "San Diego": "CA",
    "San Francisco": "CA", "San Mateo": "CA", "Santa Clara": "CA", "Santa Monica": "CA",
    "Seattle": "WA", "South San Francisco": "CA", "Stamford": "CT", "Sunnyvale": "CA",
    "Tampa": "FL", "Washington": "DC", "West Palm Beach": "FL",
}  # fmt: skip
_CITY_NAMES = {name.casefold(): name for name in CITIES}
_ALIASES = {
    "new york city": "New York", "nyc": "New York", "new york metro": "New York",
    "manhattan": "New York", "sf": "San Francisco", "sf bay area": "San Francisco",
    "san francisco bay area": "San Francisco", "bay area": "San Francisco",
    "washington dc": "Washington", "washington d.c.": "Washington", "washington d.c": "Washington",
    "sea": "Seattle", "chi": "Chicago", "atl": "Atlanta", "ssf": "South San Francisco",
}  # fmt: skip

#: Codes that are also a country's or another country's region, with cities found there.
#: "Toronto, CA" is Canada, "Berlin, DE" Germany, "Perth, WA" Western Australia.
_ELSEWHERE = frozenset({
    "belem", "belém", "berlin", "blumenau", "bogota", "bogotá", "bonn", "british columbia",
    "buenos aires", "calgary", "cali", "casablanca", "cologne", "dresden", "dusseldorf",
    "düsseldorf", "edmonton", "florianopolis", "florianópolis", "frankfurt", "haifa", "hamburg",
    "herzliya", "jakarta", "jerusalem", "joinville", "leipzig", "medellin", "medellín", "milan",
    "milano", "montreal", "munich", "ontario", "ottawa", "panama", "perth", "quebec", "rabat",
    "ramat gan", "stuttgart", "tbilisi", "tel aviv", "toronto", "vancouver", "waterloo",
    "winnipeg",
})  # fmt: skip
#: IN after a town is India far more often than Indiana, so only these are Indiana.
_INDIANA = frozenset(
    {"indianapolis", "fort wayne", "carmel", "fishers", "evansville", "south bend"}
)

_US = re.compile(r"(?i:\bunited\s+states(?:\s+o[fr]\s+america)?\b|\bu\.s\.(?:a\.?)?)|\bUSA?\b")
#: Other countries: next to one of these a short code is not a US state.
_ABROAD = re.compile(
    r"^(?:canada|can|mexico|germany|deutschland|united\s+kingdom|uk|england|ireland|france|spain|"
    r"italy|netherlands|poland|portugal|sweden|israel|australia|singapore|japan|brazil|colombia|"
    r"argentina|chile|costa\s+rica|panama|indonesia|morocco|india|europe|emea|apac|latam)$",
    re.I,
)
#: Words beside a place that say nothing about where it is.
_NOISE = re.compile(
    r"^(?:amer|namer|flexible|p[sd]?t|e[sd]?t|c[sd]t|mso|hq|headquarters|office|metro|"
    r"travel[\s-]required|update\s+location|"
    r"(?:(?:north|south|mid)-?\s*)?(?:east|west|central|atlantic|south|north)(?:ern)?(?:\s+coast)?)$",
    re.I,
)
_AFTER_NAME = re.compile(r"\s+(?:metro|hq|headquarters|office)$", re.I)  # "Pleasanton HQ"
_WORK_WORDS = re.compile(
    r"\b(?:remote(?:[\s-](?:friendly|first|only))?|work\s+from\s+home|wfh|distributed|hybrid|"
    r"on-?site|in-?office|fully|anywhere)\b|\b(?:based\s+)?in(?:\s+the)?\s+(?=\S)",
    re.I,
)
_SPLIT = re.compile(r"[,()\[\]|:/]|\s[-\u2013]|[-\u2013]\s")
#: "Chicago or Seattle"; in capitals only before a name, since OR is Oregon too.
_SEVERAL = re.compile(r"\s+(?:or|and|&)\s+|\s+OR\s+(?=[A-Z][a-z])")
_CODED = re.compile(r"\bUSA?-")


@dataclass(frozen=True)
class UsPlace:
    city: str | None = None
    state: str | None = None  # its code

    @property
    def label(self) -> str:
        if self.city:
            return ", ".join(x for x in (self.city, self.state, COUNTRY) if x)
        return f"{STATES[self.state]}, {COUNTRY}" if self.state else COUNTRY


def read_us(text: str, remote: bool = False) -> tuple[UsPlace, ...]:
    """The US places ``text`` names, or none when it is not clearly in the US."""
    said = bool(_US.search(text))
    tokens = _tokens(text)
    if not said and any(_ABROAD.match(t) for t in tokens):
        return ()
    tokens = [t for t in tokens if not (_ABROAD.match(t) or _NOISE.match(t))]
    states, names = _states(tokens, said, remote)
    cities = [_city(n) for n in names]
    if not said and any(c.casefold() in _ELSEWHERE for c in cities):
        return ()

    known = tuple(UsPlace(c, CITIES[c]) for c in cities if c in CITIES)
    if len(states) == 1 and cities:  # one city, or "Santa Clara or Mountain View, CA"
        return tuple(UsPlace(c, states[0]) for c in cities)
    if states and not cities:
        return tuple(UsPlace(state=s) for s in states)
    if states and len(known) == len(cities):  # "Chicago, Illinois or Colorado"
        spare = [s for s in states if s not in {p.state for p in known}]
        return known + tuple(UsPlace(state=s) for s in spare)
    if known and (said or len(known) == len(cities)):
        return known
    if said and len(cities) == 1 and not states:
        return (UsPlace(cities[0]),)
    return (UsPlace(),) if said and (remote or not cities) else ()


def _tokens(text: str) -> list[str]:
    if _CODED.search(text):  # "US-CA-Menlo Park": here a plain hyphen separates too
        text = text.replace("-", ",")
    text = _WORK_WORDS.sub(" , ", _US.sub(" , ", text))
    parts = (p for piece in _SPLIT.split(text) for p in _SEVERAL.split(piece))
    tidy = (_AFTER_NAME.sub("", " ".join(p.split()).strip(" -\u2013;")) for p in parts)
    return [t for t in tidy if t]


def _states(tokens: list[str], said: bool, remote: bool) -> tuple[list[str], list[str]]:
    """The codes of the states among the tokens, and what is left: names of cities."""
    if len(tokens) == 1 and not remote and tokens[0].casefold() == "new york":
        return [], tokens  # alone, New York is the city; Washington is the state
    states: list[str] = []
    names: list[str] = []
    for i, token in enumerate(tokens):
        others = tokens[:i] + tokens[i + 1 :]
        plain = token.casefold().replace("d.c.", "dc").replace("d.c", "dc")
        named = "DC" if plain == "dc" else _STATE_NAMES.get(plain)
        if named and others and _is_city(plain, named, others, first=not names):
            names.append(token if plain != "dc" else "Washington")
            continue
        code = named or (token if token in STATES else None)
        if code and not named and not said:
            code = _sure(code, others, remote)
        if code is None:
            names.append(token)
        elif code not in states:
            states.append(code)
    return states, names


def _is_city(plain: str, code: str, others: list[str], first: bool) -> bool:
    """New York and Washington are cities too: before their state ("New York, NY",
    "Washington, DC") and in a list of cities ("Chicago, New York, Seattle")."""
    if plain not in ("new york", "washington", "dc"):
        return False
    if first and plain != "dc":
        return True
    homes = {CITIES.get(_city(o)) for o in others} - {None}
    return bool(homes) and code not in homes


def _sure(code: str, others: list[str], remote: bool) -> str | None:
    """A bare code is a state after a city; alone only for remote work, "Remote - TX"."""
    if code == "IN":
        return code if any(o.casefold() in _INDIANA for o in others) else None
    if others:
        return code
    return code if remote and code != "DE" else None


def _city(name: str) -> str:
    key = name.casefold()
    return _ALIASES.get(key) or _CITY_NAMES.get(key) or name
