"""Pre-score rules (R4, JOB-38): five dimensions, each a fraction from 0 to 1.

Nothing here touches the database: give it a posting and a profile, get a breakdown.
The same inputs always give the same score (``now`` only moves freshness).

Each dimension's fraction is multiplied by the profile's weight for it; the total is
their sum, 0 to 100. A mismatch lowers a dimension, it never hides a posting. When a
posting does not say something (no skills found, no experience range, no location), that
dimension gets ``NEUTRAL``: missing information is not evidence of a bad fit.

* **Role fit**: the title against the profile's target roles, through the role families
  in ``src/jobops/data/roles.yaml``. Strong phrase 1.0, related 0.6, any other
  engineer/developer title 0.25, non-engineering titles 0. Seniority words above the
  profile's experience band scale it down ("Principal" for a 0-3 year profile).
* **Skills**: posting skills covered by the experience bank (``match_skills``), out of at
  most ``SKILLS_ENOUGH``: postings list nice-to-haves, so covering 6 of 12 is full marks.
* **Experience**: 1.0 when the posting's range overlaps the band; minus 25% for each year
  the posting asks above the band, minus 15% for each year it sits below it.
* **Location**: a place of the profile in an accepted work mode 1.0; work mode unknown 0.7;
  a mode the profile does not want 0.3; remote within a wanted country 1.0 (worldwide 0.8)
  when the profile accepts remote there, 0.5 when only people in another US state may do it;
  elsewhere in a wanted country 0.2; outside the wanted countries 0.
* **Freshness**: posted within ``FRESH_DAYS`` 1.0, falling to 0 at ``STALE_DAYS``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from jobops.postings.location import region_of_place
from jobops.postings.skills import match_skills
from jobops.postings.us_places import STATES
from jobops.regions import REGIONS, Region

#: Bump when a rule changes, so stored scores are recomputed.
#: How a title fits a role
type Match = Literal["exact", "related"]

#: The level in a title: "II", "L5" or "3"
LEVEL = re.compile(r"i{1,3}|iv|v|l?\d")

RULES_VERSION = 4

#: A job that takes nobody who needs a visa, for a person who does: no points for the location,
#: and this share of those for the role. It is lower in the list, not hidden (JOB-113).
NO_VISA_ROLE = 0.5
NO_VISA = "not open to someone who needs a visa"

DIMENSIONS = ("role_fit", "skills", "experience", "location", "freshness")
NEUTRAL = 0.5

STRONG, RELATED, GENERIC = 1.0, 0.6, 0.25
SKILLS_ENOUGH = 6
YEAR_SHORT_PENALTY = 0.25  # per year the posting asks above the band
YEAR_OVER_PENALTY = 0.15  # per year the posting sits below the band
FRESH_DAYS, STALE_DAYS = 3, 30
MODE_UNKNOWN, MODE_UNWANTED, ELSEWHERE, REMOTE_WORLDWIDE = 0.7, 0.3, 0.2, 0.8

#: Title words that mean a level, and the band maximum (years) below which they are a
#: stretch, with the factor role fit is scaled by. Checked in order; the first hit wins.
SENIORITY: tuple[tuple[str, float, float], ...] = (
    (r"director|head of|vice president|vp|chief|cto", 12, 0.1),
    (r"principal|distinguished|staff|architect", 8, 0.3),
    (r"engineering manager|manager|lead", 5, 0.5),
    (r"senior|sr|snr|iii|iv", 4, 0.75),
)
#: Entry-level words, a stretch the other way for a profile whose band starts at 3+ years.
ENTRY = r"intern|internship|trainee|junior|jr|graduate|fresher|entry level|apprentice"


# --- inputs and output -----------------------------------------------------------------


@dataclass(frozen=True)
class PostingFacts:
    title: str
    skills: Sequence[str] = ()
    experience_min: float | None = None
    experience_max: float | None = None
    locations: Sequence[str] = ()
    work_mode: str = "unknown"
    closed_to_visas: bool = False  # a US job for people who need no visa (JOB-113)
    posted_at: datetime | None = None


_STATE_CODES = {name: code for code, name in STATES.items()}


@dataclass(frozen=True)
class Place:
    #: As in postings ("Bengaluru", "Austin, TX"); a US state, or a country for more than
    #: remote work: anywhere in it
    city: str
    work_modes: frozenset[str]
    region: str = "india"

    @property
    def state(self) -> str | None:
        """The code of the US state it is in."""
        if self.region != "us":
            return None
        return _STATE_CODES.get(self.city) or self.city.partition(", ")[2] or None

    def covers(self, place: str) -> bool:
        """Whether a posting's place, without its country, is this one or in this state."""
        if self.city == REGIONS[self.region].country and self.work_modes - {"remote"}:
            return True
        whole_state = self.region == "us" and self.city in _STATE_CODES
        return place == self.city or (whole_state and place.endswith(f", {self.state}"))


@dataclass(frozen=True)
class ProfileFacts:
    target_roles: Sequence[str]
    experience_min: float
    experience_max: float
    places: Sequence[Place]
    weights: Mapping[str, int]
    bank_skills: Sequence[str] = ()
    needs_sponsorship: bool = False

    @property
    def countries(self) -> str:
        wanted = {p.region for p in self.places}
        return " and ".join(r.country for r in REGIONS.values() if r.name in wanted)

    def accepts_remote(self, region: str | None = None) -> bool:
        """In this region, or in any."""
        return any(
            "remote" in p.work_modes for p in self.places if region is None or p.region == region
        )


@dataclass(frozen=True)
class Breakdown:
    fractions: dict[str, float]
    points: dict[str, float]
    total: float
    matched_skills: tuple[str, ...] = ()
    missing_skills: tuple[str, ...] = ()
    notes: dict[str, str] = field(default_factory=dict[str, str])


# --- role families ---------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Family(_Strict):
    name: str
    names: tuple[str, ...] = Field(min_length=1)
    strong: tuple[str, ...] = Field(min_length=1)
    related: tuple[str, ...] = ()
    related_engineering: tuple[str, ...] = ()
    offered: bool = True


class RoleFamilies(_Strict):
    families: tuple[Family, ...] = Field(min_length=1)
    excluded: tuple[str, ...] = ()
    generic: tuple[str, ...] = ()
    unrelated: tuple[str, ...] = ()


def normalize(text: str) -> str:
    """Lower case; "-", "/", "," and brackets become spaces; spaces squashed."""
    return " ".join(re.sub(r"[-_/,|()\[\]:;]+", " ", text.casefold()).split())


def _words(title: str) -> str:
    """A normalized title without its levels: "engineer ii ai" is an "engineer ai"."""
    return " ".join(w for w in normalize(title).split() if not LEVEL.fullmatch(w))


def _phrases(words: Sequence[str]) -> re.Pattern[str] | None:
    """Whole-phrase matcher for already-normalized phrases, longest first."""
    if not words:
        return None
    alts = sorted({normalize(w) for w in words}, key=len, reverse=True)
    return re.compile(r"(?<![\w+#])(?:" + "|".join(map(re.escape, alts)) + r")(?![\w+#])")


@dataclass(frozen=True)
class _CompiledFamily:
    name: str
    strong: re.Pattern[str]
    related: re.Pattern[str] | None = None
    related_engineering: re.Pattern[str] | None = None
    offered: bool = True


@dataclass(frozen=True)
class RoleIndex:
    by_name: dict[str, _CompiledFamily]
    excluded: re.Pattern[str] | None
    generic: re.Pattern[str] | None
    unrelated: re.Pattern[str] | None

    @classmethod
    def parse(cls, text: str) -> RoleIndex:
        spec = RoleFamilies.model_validate(yaml.safe_load(text))
        by_name: dict[str, _CompiledFamily] = {}
        for fam in spec.families:
            strong = _phrases(fam.strong)
            assert strong is not None  # noqa: S101 - min_length=1 above
            compiled = _CompiledFamily(
                fam.name,
                strong,
                _phrases(fam.related),
                _phrases(fam.related_engineering),
                fam.offered,
            )
            for name in (fam.name, *fam.names):
                by_name[normalize(name)] = compiled
        return cls(
            by_name, _phrases(spec.excluded), _phrases(spec.generic), _phrases(spec.unrelated)
        )

    def family(self, target_role: str) -> _CompiledFamily:
        """The family a target role belongs to; an unknown role is its own family."""
        known = self.by_name.get(normalize(target_role))
        if known:
            return known
        strong = _phrases([_words(target_role) or target_role])
        assert strong is not None  # noqa: S101 - one phrase given
        return _CompiledFamily(target_role, strong)

    def match(self, title: str, role: str) -> Match | None:
        """Whether a title is this role, or only close to it, at any level."""
        t = _words(title)
        if self.excluded and self.excluded.search(t):
            return None
        family = self.family(role)
        if family.strong.search(t):
            return "exact"
        if self.unrelated and self.unrelated.search(t):
            return None
        if family.related and family.related.search(t):
            return "related"
        engineering = self.generic and self.generic.search(t)
        if engineering and family.related_engineering and family.related_engineering.search(t):
            return "related"
        return None


def roles_path() -> Path:
    return Path(str(resources.files("jobops") / "data" / "roles.yaml"))


@cache
def default_roles() -> RoleIndex:
    return RoleIndex.parse(roles_path().read_text(encoding="utf-8"))


# --- dimensions ------------------------------------------------------------------------


def role_fit(
    title: str, profile: ProfileFacts, roles: RoleIndex | None = None
) -> tuple[float, str]:
    """Best match of the title against any target role, scaled for seniority."""
    roles = roles or default_roles()
    t = normalize(title)
    if roles.excluded and roles.excluded.search(t):
        return 0.0, "not an engineering role"
    best, why = 0.0, "no target role in the title"
    for target in profile.target_roles:
        match roles.match(title, target):
            case "exact":
                score, how = STRONG, "matches"
            case "related":
                score, how = RELATED, "related to"
            case None:
                continue
        if score > best:
            best, why = score, f"{how} {roles.family(target).name}"
    if best == 0.0 and roles.generic and roles.generic.search(t):
        best, why = GENERIC, "engineering role outside the targets"
    factor, level = seniority_factor(t, profile)
    if factor < 1.0 and best > 0.0:
        why += f"; {level} for a {_band(profile)} band (x{factor:g})"
    return best * factor, why


def is_role(title: str, role: str, roles: RoleIndex | None = None) -> bool:
    """Whether a title is this role itself, not just related to it, at any level."""
    return role_match(title, role, roles) == "exact"


def role_match(title: str, role: str, roles: RoleIndex | None = None) -> Match | None:
    """Whether a title is this role, or only close to it."""
    return (roles or default_roles()).match(title, role)


def seniority_factor(normalized_title: str, profile: ProfileFacts) -> tuple[float, str]:
    # "Member of Technical Staff" is a job family, not a Staff-level title.
    normalized_title = normalized_title.replace("member of technical staff", "mts")
    for pattern, below, factor in SENIORITY:
        m = re.search(rf"(?<!\w)(?:{pattern})(?!\w)", normalized_title)
        if m:
            return (factor, m.group(0)) if profile.experience_max < below else (1.0, m.group(0))
    m = re.search(rf"(?<!\w)(?:{ENTRY})(?!\w)", normalized_title)
    if m and profile.experience_min >= 3:
        return 0.5, m.group(0)
    return 1.0, ""


def skills_fit(
    posting_skills: Sequence[str], bank_skills: Sequence[str]
) -> tuple[float, tuple[str, ...], tuple[str, ...], str]:
    if not posting_skills:
        return NEUTRAL, (), (), "no skills found in the posting"
    m = match_skills(posting_skills, bank_skills)
    wanted = len(m.matched) + len(m.missing)
    fraction = min(1.0, len(m.matched) / min(wanted, SKILLS_ENOUGH))
    return fraction, m.matched, m.missing, f"{len(m.matched)} of {wanted} skills"


def experience_fit(
    posting_min: float | None, posting_max: float | None, profile: ProfileFacts
) -> tuple[float, str]:
    if posting_min is None and posting_max is None:
        return NEUTRAL, "no experience range in the posting"
    lo = posting_min if posting_min is not None else posting_max
    hi = posting_max if posting_max is not None else lo
    assert lo is not None and hi is not None  # noqa: S101 - one of them is set
    asked = f"{lo:g}-{hi:g}" if hi != lo else (f"{lo:g}+" if posting_max is None else f"{lo:g}")
    if lo > profile.experience_max:
        gap = lo - profile.experience_max
        return max(0.0, 1 - gap * YEAR_SHORT_PENALTY), f"asks {asked} yrs, {gap:g} above band"
    if hi < profile.experience_min:
        gap = profile.experience_min - hi
        return max(0.0, 1 - gap * YEAR_OVER_PENALTY), f"asks {asked} yrs, {gap:g} below band"
    return 1.0, f"asks {asked} yrs, within band"


def location_fit(
    locations: Sequence[str], work_mode: str, profile: ProfileFacts
) -> tuple[float, str]:
    if not locations:
        return NEUTRAL, "no location in the posting"
    best, why = 0.0, f"outside {profile.countries or 'the wanted countries'}"
    for label in locations:
        score, reason = _place_fit(label, work_mode, profile)
        if score > best:
            best, why = score, reason
    return best, why


def _place_fit(label: str, work_mode: str, profile: ProfileFacts) -> tuple[float, str]:
    place, region = _read_label(label)
    remote = place.partition(",")[0] == "Remote" or work_mode == "remote"
    if region is None:
        return _remote_abroad(label, profile) if remote else _outside(label, profile)
    wanted = [p for p in profile.places if p.region == region.name]
    if not wanted:
        return _outside(label, profile, remote)
    if remote:
        if not profile.accepts_remote(region.name):
            return MODE_UNWANTED, f"{label}: remote not wanted"
        state = place.removeprefix("Remote").strip(", ") if place.startswith("Remote,") else ""
        if state and state not in {p.state for p in wanted}:
            return NEUTRAL, f"{label}: remote, perhaps only from {state}"
        return 1.0, f"{label}: remote in {region.country}"
    for want in wanted:
        if want.covers(place):
            if work_mode == "unknown":
                return MODE_UNKNOWN, f"{label}: work mode not stated"
            if work_mode in want.work_modes:
                return 1.0, f"{label} {work_mode}"
            return MODE_UNWANTED, f"{label} {work_mode}: mode not wanted"
    return ELSEWHERE, f"{label}: not a target city"


def _read_label(label: str) -> tuple[str, Region | None]:
    """ "Austin, TX, United States" is "Austin, TX" in the US; a country is a place in itself."""
    for region in REGIONS.values():
        if label == region.country:
            return label, region
        if label.endswith(f", {region.country}"):
            return label.removesuffix(f", {region.country}"), region
    return label, None


def _outside(label: str, profile: ProfileFacts, remote: bool = False) -> tuple[float, str]:
    wanted = profile.countries or "the wanted countries"
    return 0.0, f"{label}: {'remote ' if remote else ''}outside {wanted}"


def _remote_abroad(label: str, profile: ProfileFacts) -> tuple[float, str]:
    """Remote work that is open to the whole world or a part of it."""
    scope = label.partition(",")[2].strip()
    here = {"Anywhere": None, "APAC": "india"}
    if scope not in here or (here[scope] and here[scope] not in {p.region for p in profile.places}):
        return _outside(label, profile, remote=True)
    if not profile.accepts_remote(here[scope]):
        return MODE_UNWANTED, f"{label}: remote not wanted"
    return REMOTE_WORLDWIDE, f"{label}: remote, open {scope.lower()}"


def freshness_fit(posted_at: datetime | None, now: datetime) -> tuple[float, str]:
    if posted_at is None:
        return NEUTRAL, "no posting date"
    days = max(0.0, (now - posted_at).total_seconds() / 86400)
    if days <= FRESH_DAYS:
        fraction = 1.0
    elif days >= STALE_DAYS:
        fraction = 0.0
    else:
        fraction = 1 - (days - FRESH_DAYS) / (STALE_DAYS - FRESH_DAYS)
    return fraction, f"posted {days:.0f} days ago"


# --- total -----------------------------------------------------------------------------


def prescore(
    posting: PostingFacts, profile: ProfileFacts, now: datetime, roles: RoleIndex | None = None
) -> Breakdown:
    """Score one posting for one profile."""
    notes: dict[str, str] = {}
    fractions: dict[str, float] = {}
    fractions["role_fit"], notes["role_fit"] = role_fit(posting.title, profile, roles)
    skills, matched, missing, notes["skills"] = skills_fit(posting.skills, profile.bank_skills)
    fractions["skills"] = skills
    fractions["experience"], notes["experience"] = experience_fit(
        posting.experience_min, posting.experience_max, profile
    )
    fractions["location"], notes["location"] = location_fit(
        posting.locations, posting.work_mode, profile
    )
    if profile.needs_sponsorship and posting.closed_to_visas:
        fractions["role_fit"] *= NO_VISA_ROLE
        notes["role_fit"] += f"; {NO_VISA} (x{NO_VISA_ROLE:g})"
        fractions["location"], notes["location"] = 0.0, NO_VISA
    fractions["freshness"], notes["freshness"] = freshness_fit(posting.posted_at, now)
    points = {d: round(fractions[d] * profile.weights.get(d, 0), 1) for d in DIMENSIONS}
    return Breakdown(
        fractions={d: round(f, 3) for d, f in fractions.items()},
        points=points,
        total=round(sum(points.values()), 1),
        matched_skills=matched,
        missing_skills=missing,
        notes=notes,
    )


def _band(profile: ProfileFacts) -> str:
    return f"{profile.experience_min:g}-{profile.experience_max:g} yr"


def profile_facts(
    target_roles: Sequence[str],
    experience_min: float,
    experience_max: float,
    locations: Sequence[Mapping[str, Any]],
    weights: Mapping[str, int],
    bank_skills: Sequence[str],
    needs_sponsorship: bool = False,
) -> ProfileFacts:
    """Build ``ProfileFacts`` from a ``profile`` row's columns."""
    return ProfileFacts(
        target_roles=tuple(target_roles),
        experience_min=float(experience_min),
        experience_max=float(experience_max),
        places=tuple(
            Place(
                str(loc["city"]),
                frozenset(str(m) for m in loc.get("work_modes", ())),
                region_of_place(str(loc["city"])),
            )
            for loc in locations
        ),
        weights=dict(weights),
        bank_skills=tuple(bank_skills),
        needs_sponsorship=needs_sponsorship,
    )
