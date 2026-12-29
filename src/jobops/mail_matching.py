"""Which application is a company's email about? (JOB-118)

Written rules only: no model reads the email, and nothing in it is followed. A wrong match is
worse than none, so what is not clear is left for the person: ``match`` returns the
applications that fit. One is a match, several are a choice, none is an unmatched email.

First the company, by the strongest sign there is, and weaker ones are not looked at then:

1. the sender: its domain (``jobs@example.com``) or its name (``Example Corp Hiring Team``);
2. the subject, when the email came through a job system or speaks of an application;
3. the text, only when it came through a job system, which sends for every company from its
   own domain. Any other sender may name companies for any reason.

Then the job, when there are several applications at that company: those whose title is in
the subject, else in the text. When no title is, all of them are a choice. ``acknowledged``
picks one for an acknowledgement, by the time.

An email the person forwarded by hand has them as its sender. ``original`` reads the first
sender and subject from the forwarded part.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from email.utils import parseaddr

from jobops.postings.dedupe import normalize_company, normalize_title

#: Job systems send for many companies from their own domains, so the domain names no company.
JOB_SYSTEMS = (
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
    "workablemail.com",
    "keka.com",
    "kekamail.com",
)
#: A subject that speaks of an application, not a newsletter that names a company.
ABOUT_APPLYING = re.compile(
    r"\b(?:appl(?:y|ying|ied|ication|icant)|interview|candida(?:te|cy)|assessment"
    r"|next steps?|your interest)\b",
    re.I,
)
#: Endings a company often leaves out of its domain: "Example AI" at example.com.
LEFT_OUT = frozenset({"ai", "hq", "io", "software", "systems", "tech"})
#: Domains such as example.co.in: the name stands before both parts.
SECOND_LEVEL = frozenset({"ac", "co", "com", "gov", "net", "org"})
#: A shorter name says too little as a domain without its ending.
MIN_CORE = 4
#: An acknowledgement comes soon after applying, and the job is marked soon after too.
ACKNOWLEDGED_WITHIN = timedelta(days=2)
#: The next application must be this much further away, or it could be either.
CLEARLY_FURTHER = 3
AT_LEAST_FURTHER = timedelta(minutes=30)

FORWARDED_SUBJECT = re.compile(r"^\s*(?:fwd?|fw)\s*:", re.I)
_FORWARDED_START = re.compile(
    r"^[>\s]*(?:-+\s*(?:forwarded message|original message)\s*-+|begin forwarded message:)\s*$",
    re.I | re.M,
)
_FORWARDED_LINE = re.compile(r"^[>\s*]*(from|subject)\s*:[\s*]*(.+?)[\s*]*$", re.I | re.M)
#: The forwarded sender and subject stand right after the start.
_FORWARDED_HEAD = 2000


@dataclass(frozen=True)
class Email:
    sender: str
    subject: str
    text: str = ""


@dataclass(frozen=True)
class Applied:
    """One application an email can be about."""

    id: int
    company: str
    title: str
    at: datetime | None = None  # when it was marked as applied


def original(email: Email) -> Email:
    """A hand-forwarded email as the company sent it; any other email as it is."""
    if not FORWARDED_SUBJECT.match(email.subject):
        return email
    start = _FORWARDED_START.search(email.text)
    if start is None:
        return email
    found: dict[str, str] = {}
    for line in _FORWARDED_LINE.finditer(email.text[start.end() :][:_FORWARDED_HEAD]):
        found.setdefault(line[1].lower(), " ".join(line[2].split()))
    if "from" not in found:
        return email
    return replace(
        email,
        sender=found["from"],
        subject=found.get("subject", FORWARDED_SUBJECT.sub("", email.subject).strip()),
    )


def match(email: Email, applied: Iterable[Applied]) -> list[Applied]:
    """The applications this email can be about; see the module's text for the rules."""
    email = original(email)
    at_company = _company(email, list(applied))
    if len(at_company) <= 1:
        return at_company
    for text in (email.subject, email.text):
        named = _titles_in(text, at_company)
        if named:
            return named
    return at_company


def acknowledged(received_at: datetime, applied: Sequence[Applied]) -> list[Applied]:
    """The one application whose time fits an acknowledgement, or all of them when none
    clearly does."""
    by_distance = sorted((abs(a.at - received_at), a.id, a) for a in applied if a.at)
    if len(applied) < 2 or len(by_distance) < len(applied):
        return list(applied)
    nearest, second = by_distance[0][0], by_distance[1][0]
    clear = second >= max(nearest * CLEARLY_FURTHER, nearest + AT_LEAST_FURTHER)
    return [by_distance[0][2]] if nearest <= ACKNOWLEDGED_WITHIN and clear else list(applied)


def about_applying(email: Email) -> bool:
    """Whether its sender and subject look like an email about an application, to any company."""
    return via_job_system(email) or bool(ABOUT_APPLYING.search(email.subject))


def via_job_system(email: Email) -> bool:
    return _host(email.sender)[1] is not None


def names_title(text: str, job: Applied) -> bool:
    return bool(_titles_in(text, [job]))


def _host(sender: str) -> tuple[str, str | None]:
    """The sender's host, and the job system it belongs to, if any."""
    host = parseaddr(sender)[1].rpartition("@")[2].lower().rstrip(".")
    return host, next((s for s in JOB_SYSTEMS if host == s or host.endswith(f".{s}")), None)


def _company(email: Email, applied: Sequence[Applied]) -> list[Applied]:
    name = parseaddr(email.sender)[0]
    host, system = _host(email.sender)
    labels = _names_in_host(host, system)

    signs: list[Callable[[Applied], bool]] = [
        lambda a: bool(labels & _domain_names(a.company)) or _names(name, a.company, exact=False)
    ]
    if system or ABOUT_APPLYING.search(email.subject):
        signs.append(lambda a: _names(email.subject, a.company))
    if system:
        signs.append(lambda a: _names(email.text, a.company))
    for sign in signs:
        found = [a for a in applied if sign(a)]
        if found:
            return found
    return []


def _names_in_host(host: str, system: str | None) -> frozenset[str]:
    """The parts of a sender's host that can be the company's name."""
    if system:  # example.keka.com
        parts = host.removesuffix(system).strip(".").split(".")
    else:  # only the registered name: anyone can put a company's name before their own
        parts = host.split(".")[:-1]
        if len(parts) > 1 and parts[-1] in SECOND_LEVEL:
            parts.pop()
        parts = parts[-1:]
    return frozenset(p.replace("-", "") for p in parts if p)


def _domain_names(company: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9]+", company.lower())
    core = normalize_company(company).split()
    names = {"".join(words), "".join(core)}
    while len(core) > 1 and core[-1] in LEFT_OUT:
        core.pop()
    short = "".join(core)
    if len(short) >= MIN_CORE:
        names.add(short)
    return frozenset(names)


def _names(text: str, company: str, exact: bool = True) -> bool:
    """Whether the text names the company as whole words. ``exact`` minds upper and lower
    case, so that "take a glance" is not the company Glance."""
    words = re.findall(r"\w+", company)
    if not words:
        return False
    pattern = r"[\W_]*".join(re.escape(w) for w in words)
    return re.search(rf"(?<!\w){pattern}(?!\w)", text, 0 if exact else re.I) is not None


def _titles_in(text: str, applied: Collection[Applied]) -> list[Applied]:
    """Applications whose title the text names. The longest titles are looked for first and
    taken out, so "Senior Data Engineer" does not also count as "Data Engineer"."""
    rest = f" {normalize_title(text)} "
    named: list[Applied] = []
    for title in sorted({normalize_title(a.title) for a in applied}, key=len, reverse=True):
        if title and f" {title} " in rest:
            rest = rest.replace(f" {title} ", " | ")
            named += [a for a in applied if normalize_title(a.title) == title]
    return sorted(named, key=lambda a: a.id)
