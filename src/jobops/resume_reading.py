"""A first draft of a person's details from the text of their resume (JOB-126).

Simple rules, no model: they look for the usual headings, for dates and for well-known words.
What they are not sure about stays empty, and nothing is made up. The person corrects the
draft before JobOps uses any of it (``jobops.details``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from jobops.postings.location import canonical_city
from jobops.postings.skills import canonical_skill, extract_skills
from jobops.postings.us_places import STATES
from jobops.role_tailoring.inputs import EMAIL, LINK, PHONE
from jobops.scoring.rules import default_roles, is_role

type Draft = dict[str, Any]

HEADINGS = {
    "summary": "summary|professional summary|career summary|profile|about|about me|objective"
    "|career objective",
    "jobs": "experience|work experience|professional experience|employment|employment history"
    "|work history|career history|internships?|internship experience",
    "projects": "projects|personal projects|academic projects|key projects|selected projects",
    "skills": "skills|technical skills|key skills|core skills|skills and tools|technologies"
    "|technical expertise|core competencies|skills & tools|tools and technologies",
    "education": "education|academic background|qualifications|education and training"
    "|academic qualifications|educational qualifications",
    "certifications": "certifications?|certificates|licenses and certifications"
    "|licenses & certifications|courses and certifications",
    "": "achievements|awards|awards and achievements|languages|interests|hobbies|references"
    "|declaration|publications|personal details|volunteering|activities|extracurricular activities",
}
_HEADINGS = {
    section: re.compile(f"(?:{words})", re.IGNORECASE) for section, words in HEADINGS.items()
}

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_POINT = rf"(?:{_MONTH}[\s,']*(?:19|20)\d\d|(?:0?[1-9]|1[0-2])/(?:19|20)\d\d|(?:19|20)\d\d)"
_NOW = r"(?:present|current|now|today|till\s+date|to\s+date|ongoing)"
PERIOD = re.compile(
    rf"\(?\b(?P<start>{_POINT}|{_MONTH})\s*(?:-|\u2013|\u2014|\bto\b|\buntil\b)\s*(?P<end>{_POINT}|{_NOW})\b\)?",
    re.IGNORECASE,
)
_MARK = re.compile(r"^(?:[•▪●○◦\u2023·\u2219■□➢➤✓✔*]|[-\u2013\u2014](?=\s))\s*")
_BETWEEN = re.compile(r"\s+[|•·\u2013\u2014-]\s+|\s*\|\s*|\t+|\s+(?:at|@)\s+")
_TITLE = re.compile(
    r"\b(?:engineer|developer|intern|administrator|admin|analyst|manager|lead|consultant"
    r"|architect|assistant|tester|specialist|scientist|designer|associate|trainee|officer"
    r"|programmer|sre|dba|freelancer?|head|director|technician|executive)\b",
    re.IGNORECASE,
)
_DEGREE = re.compile(
    r"\b(?:b\.?\s?tech|m\.?\s?tech|b\.?e\.?|m\.?s\.?|b\.?\s?sc|m\.?\s?sc|bca|mca|mba|bba|ph\.?\s?d"
    r"|bachelor(?:['\u2019]?s)?|master(?:['\u2019]?s)?|diploma|intermediate|associate degree)"
    r"(?=[\s,.:(-]|$)",
    re.IGNORECASE,
)
_SCHOOL = re.compile(
    r"\b(?:university|college|institute|school|academy|polytechnic|iit|nit)\b", re.IGNORECASE
)
_GRADE = re.compile(r"\b(?:c?gpa|percentage|grade)\b[^|;]{0,30}", re.IGNORECASE)
#: "Homelab: Runs k3s with Argo CD.", a project on one line
_INLINE = re.compile(
    r"(?!(?:projects?|tech\w*|tools?|stack|role|environment|description|duration|links?)\b[^:]*:)"
    r"(?P<name>[^\W_][^:]{1,79}):\s+(?P<text>\S.*)",
    re.IGNORECASE,
)
_CITY_STATE = re.compile(r"\b[A-Z][A-Za-z.'-]*(?: [A-Z][A-Za-z.'-]*){0,3}, ([A-Z]{2})\b")
LONGEST_HEADER = 160


@dataclass(frozen=True)
class Period:
    """``start`` and ``end`` as ``2025-01`` where the resume names the month."""

    start: str
    end: str  # "present", or "" when not known
    said: str


def read_details(text: str, today: date) -> Draft:
    """The draft the check page starts with (``jobops.details.blank`` has the same fields)."""
    text = re.sub(r"\S{500,}", " ", text)  # no word; searching it would take minutes
    top, sections = _sections(text)
    jobs = _jobs(sections.get("jobs", []))
    head = [line for line in top if line][:8]
    titles = [str(job["title"]) for job in jobs] + head[1:3]
    # "Software Engineering Intern" has been a software engineer
    titles = [re.sub(r"(?i)\bengineering\b", "engineer", title) for title in titles]
    known = [f for f in families() if any(is_role(title, f) for title in titles)]
    years = _years(jobs, today)
    return {
        "name": _name(head),
        "email": _first(EMAIL, text).strip("|,;<>()"),
        "phone": next(
            (m.group() for m in PHONE.finditer(text) if sum(map(str.isdigit, m.group())) >= 10), ""
        ),
        "location": _city(head),
        "links": _links([*top, *sections.get("", [])]),
        "summary": " ".join(sections.get("summary", [])),
        "roles": known,
        "sponsorship": False,
        "other_roles": [] if known or not jobs else [str(jobs[0]["title"])],
        "years_from": "" if years is None else str(max(0, math.floor(years) - 1)),
        "years_to": "" if years is None else str(math.ceil(years) + 2),
        "jobs": jobs,
        "projects": _projects(sections.get("projects", [])),
        "skills": _skills(text, sections.get("skills", [])),
        "education": _education(sections.get("education", [])),
        "certifications": [
            name
            for line in sections.get("certifications", [])
            for part in _plain(line).split(" | ")
            if (name := part.strip())
        ],
    }


def families() -> list[str]:
    """The kinds of roles JobOps knows well and offers to a new person."""
    known = default_roles().by_name.values()
    return list(dict.fromkeys(family.name for family in known if family.offered))


def _sections(text: str) -> tuple[list[str], dict[str, list[str]]]:
    """The lines before the first heading, and those under each kind of heading."""
    top: list[str] = []
    found: dict[str, list[str]] = {}
    lines = top
    for line in filter(None, (raw.strip() for raw in text.splitlines())):
        title = " ".join(line.strip(" :-\u2013\u2014_|•").split())
        section = next((k for k, words in _HEADINGS.items() if words.fullmatch(title)), None)
        if section is not None:
            lines = found.setdefault(section, [])
        else:
            lines.append(line)
    return top, found


def _plain(line: str) -> str:
    return " ".join(_MARK.sub("", line).split())


def _first(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group() if match else ""


def _name(head: Sequence[str]) -> str:
    for line in head[:3]:
        first = re.split(r"[|,•]", line)[0].strip()
        words = first.split()
        letters = all(re.fullmatch(r"[^\W\d_][^\W\d_.'\u2019-]*\.?", w) for w in words)
        if 2 <= len(words) <= 5 and letters and not _TITLE.search(first):
            return first
    return ""


def _city(head: Iterable[str]) -> str:
    for line in head:
        for part in re.split(r"[|,•·;]", line):
            if city := canonical_city(part.strip()):
                return city
        if (place := _CITY_STATE.search(line)) and place[1] in STATES:
            return place.group()
    return ""


def _links(lines: Iterable[str]) -> list[str]:
    found = [m.group().rstrip(".,;|)") for line in lines for m in LINK.finditer(line)]
    whole = [x if x.lower().startswith("http") else f"https://{x}" for x in found]
    return list(dict.fromkeys(whole))


# --- dates ------------------------------------------------------------------------------


def _month_of(words: str, year: str = "") -> str:
    """``Jan 2025`` and ``1/2025`` give ``2025-01``; a year alone does not name a month."""
    found = re.search(r"(?:19|20)\d\d", words)
    year = found.group() if found else year
    if not year:
        return ""
    if slash := re.match(r"(\d{1,2})/", words):
        return f"{year}-{int(slash.group(1)):02d}"
    name = words[:3].lower()
    return f"{year}-{_MONTHS.index(name) + 1:02d}" if name in _MONTHS else ""


def _period(line: str) -> tuple[Period | None, str]:
    """The dates in a line, and the line without them."""
    match = PERIOD.search(line)
    if match is None:
        return None, line
    start, end = match["start"], match["end"]
    now = re.fullmatch(_NOW, end, re.IGNORECASE) is not None
    year = _first(re.compile(r"(?:19|20)\d\d"), end)  # "Jan - May 2023"
    if not re.search(r"\d", start) and not year:
        return None, line
    period = Period(
        _month_of(start, year), "present" if now else _month_of(end), match.group().strip("() ")
    )
    rest = f"{line[: match.start()]} {line[match.end() :]}"
    return period, rest.strip(" \t|,;:•·\u2013\u2014-(")


def _years(jobs: Iterable[Draft], today: date) -> float | None:
    """Years worked, counting months with two jobs once."""
    months: set[int] = set()
    for job in jobs:
        start, end = str(job["start"]), str(job["end"]) or f"{today:%Y-%m}"
        if start and not (job["said"] and not job["end"]):
            a, b = (int(x[:4]) * 12 + int(x[5:]) for x in (start, end))
            months.update(range(a, min(b, a + 600)))
    return len(months) / 12 if months else None


# --- jobs, projects, education, skills --------------------------------------------------


def _trim(part: str) -> str:
    """Without loose marks at its ends. A bracket that has its other half stays:
    ``Example Corp (Brand)``."""
    part = part.strip(" ,;")
    while part and (
        (part[0] == "(" and (part[-1] == ")" or part.count("(") > part.count(")")))
        or part[0] == ")"
    ):
        part = part[1:].strip(" ,;")
    while part and (part[-1] == "(" or (part[-1] == ")" and part.count(")") > part.count("("))):
        part = part[:-1].strip(" ,;")
    return part


def _parts(text: str) -> list[str]:
    parts = [_trim(p) for p in _BETWEEN.split(text)]
    parts = [p for p in parts if p]
    if len(parts) == 1 and "," in text:
        # Not at a comma in brackets: "Engineer (Lead, web platform)"
        cut = re.split(r",(?![^()]{0,200}\))", parts[0], maxsplit=1)
        parts = [p.strip() for p in cut]
    return parts


def _is_header(line: str) -> bool:
    return len(line) <= 90 and not _MARK.match(line) and not line.endswith((".", ";"))


def _in_a_sentence(line: str) -> bool:
    """Whether the dates in a line are part of a sentence, such as a point that goes on from the
    line above: ``spend by 73% (Feb-Apr 2026) and retired 3 clusters.``"""
    match = PERIOD.search(line)
    if match is None:
        return False
    before, after = line[: match.start()].split(), line[match.end() :].split()
    if after and after[0] in (".", ";"):
        return True
    goes_on = len(after) > 1 and after[0].isalpha() and after[0].islower()
    if goes_on and after[0] not in ("at", "as", "in"):
        return True
    if "|" in line:
        return False
    starts_low = len(before) > 1 and before[0].isalpha() and before[0].islower()
    return starts_low or (line.endswith(".") and len(before) + len(after) > 8)


def _jobs(lines: list[str]) -> list[Draft]:
    """A line with dates starts a job. Its title or company can be on the line next to it."""
    starts: list[tuple[int, Period, list[str]]] = []
    used: set[int] = set()
    for i, line in enumerate(lines):
        if len(line) > LONGEST_HEADER or _MARK.match(line) or _in_a_sentence(line):
            continue
        period, rest = _period(line)
        if period is None:
            continue
        parts = _parts(rest)
        used.add(i)
        if len(parts) < 2:
            for j in (i - 1, i + 1):
                if 0 <= j < len(lines) and j not in used and _is_header(lines[j]):
                    if _period(lines[j])[0] is not None:
                        continue
                    parts += _parts(lines[j])
                    used.add(j)
                    break
        starts.append((i, period, parts))
    jobs: list[Draft] = []
    for n, (i, period, parts) in enumerate(starts):
        title = next((p for p in parts if _TITLE.search(p)), parts[0] if parts else "")
        company = next((p for p in parts if p != title), "")
        until = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        body = [lines[j] for j in range(i + 1, until) if j not in used]
        known = bool(period.start and period.end)
        jobs.append(
            {
                "title": title,
                "company": company,
                "start": period.start,
                "end": "" if period.end == "present" else period.end,
                "said": "" if known else period.said,
                "points": _points(body),
            }
        )
    return jobs


def _join(text: str, more: str) -> str:
    """``load-`` and ``balancer`` are one word that the edge of the page has cut."""
    cut = text[-1:] == "-" and text[-2:-1].isalpha() and more[:1].islower()
    return f"{text}{'' if cut else ' '}{more}"


def _full(line: str, lines: Sequence[str]) -> bool:
    """Whether a line reaches the edge of the page, so that the next one can go on with it."""
    return len(line) >= 0.75 * max(map(len, lines))


def _points(lines: list[str]) -> list[str]:
    """One text per point. Lines of a PDF are cut at the edge of the page, so a line can go on
    with the one before it. Some PDFs also lose the marks of their points. The full stops then
    say where a point ends, if the resume uses them."""
    marked = any(_MARK.match(line) for line in lines)
    # A third of the lines is enough: a line that goes on has no full stop at its end either
    stops = 3 * sum(line.endswith((".", "!", "?")) for line in lines) >= len(lines)
    points: list[str] = []
    for i, line in enumerate(lines):
        text = _plain(line)
        if not text:
            continue
        after = lines[i + 1] if i + 1 < len(lines) else ""
        begins = bool(_MARK.match(line)) if marked else not text[0].islower()
        done = not points or points[-1][-1] in ".!?"
        if marked:
            goes_on = not begins
        else:
            goes_on = not done and (
                not begins or text[0] == "(" or (stops and _full(lines[i - 1], lines))
            )
        # "Cost and security", over the points about that
        starts_next = bool(_MARK.match(after)) if marked else after[:1].isupper()
        short = len(text) <= 50 and len(text.split()) <= 6 and text[-1] not in ".!?,;"
        if stops and done and short and starts_next and not _MARK.match(line):
            continue
        if points and goes_on:
            points[-1] = _join(points[-1], text)
        else:
            points.append(text)
    return points


def _projects(lines: list[str]) -> list[Draft]:
    found: list[Draft] = []
    bodies: list[list[str]] = []
    marked = any(_MARK.match(line) for line in lines)
    if lines and not marked and _INLINE.match(lines[0]):
        return _inline_projects(lines)
    for line in lines:
        # With marks, a wrapped line can look like a name; it starts in lower case then
        name = _is_header(line) and not line[:1].islower()
        if name and marked and bodies and bodies[-1] and len(line) > 70:
            name = False
        if name:
            link = _links([line])
            title = LINK.sub("", _period(line)[1]).strip(" |,\u2013\u2014-()")
            found.append({"name": title, "url": link[0] if link else "", "points": []})
            bodies.append([])
        elif bodies:
            bodies[-1].append(line)
    for project, body in zip(found, bodies, strict=True):
        project["points"] = _points(body)
    return [p for p in found if p["name"]]


def _inline_projects(lines: list[str]) -> list[Draft]:
    """Projects written as "Name: what it does". Any other line goes on with the one above."""
    found: list[Draft] = []
    for line in lines:
        start = _INLINE.match(line)
        if start and (not found or found[-1]["points"][0].endswith((".", "!", "?"))):
            links = _links([line])
            found.append(
                {
                    "name": LINK.sub("", start["name"]).strip(" |,\u2013\u2014-"),
                    "url": links[0] if links else "",
                    "points": [start["text"]],
                }
            )
        else:
            found[-1]["points"][0] += f" {line}"
    return found


def _education(lines: list[str]) -> list[Draft]:
    found: list[Draft] = []
    for line in map(_plain, lines):
        period, rest = _period(line)
        grade = _first(_GRADE, rest).strip(" ,;()")
        rest = _GRADE.sub("", rest).strip(" |,;()")
        finished = ""
        if period is None and (last_date := re.search(rf"\b{_POINT}$", rest, re.IGNORECASE)):
            finished = _month_of(last_date.group())
            rest = rest[: last_date.start()].strip(" |,;()") if finished else rest
        if _DEGREE.search(rest) and _SCHOOL.search(rest):
            rest = re.sub(r":\s+", " | ", rest)  # "Master's, Computer Science: Example College"
        parts = [p for p in _parts(rest) if p]
        degree = next((p for p in parts if _DEGREE.search(p)), "")
        school = next((p for p in parts if p != degree and _SCHOOL.search(p)), "")
        if degree and school and rest.count(",") > 1 and len(parts) == 2 and "|" not in rest:
            # "B.Tech, Computer Science, Example University": the subject belongs to the degree
            words = [w.strip() for w in rest.split(",")]
            at = next((i for i, w in enumerate(words) if _SCHOOL.search(w)), 1)
            degree, school = ", ".join(words[:at]) or degree, ", ".join(words[at:])
        if not (degree or school or period or grade):
            continue
        last = found[-1] if found else None
        if last is None or (degree and last["degree"]) or (school and last["school"]):
            last = {"degree": "", "school": "", "start": "", "end": "", "note": ""}
            found.append(last)
        last["degree"] = last["degree"] or degree
        last["school"] = last["school"] or school
        last["note"] = last["note"] or grade
        if period and not last["start"]:
            last["start"] = period.start
            last["end"] = "" if period.end == "present" else period.end
        last["end"] = last["end"] or finished
    return found


#: "Cloud: AWS, Docker"
_LABEL = re.compile(r"[^:,(]{1,40}:(?:\s+|$)")


def _whole(lines: list[str]) -> list[str]:
    """The lines of the skills, each with the rest of it that the edge of the page has cut."""
    labels = any(_LABEL.match(_plain(line)) for line in lines)
    whole: list[str] = []
    for i, line in enumerate(lines):
        text = _plain(line)
        last = whole[-1] if whole else ""
        cut = last.count("(") > last.count(")") or last.endswith((",", "-"))
        cut = cut or (labels and i > 0 and _full(lines[i - 1], lines))
        if last and cut and not _MARK.match(line) and not _LABEL.match(text):
            whole[-1] = _join(last, text)
        else:
            whole.append(text)
    return whole


def _listed(line: str) -> Iterable[str]:
    """What a line lists: ``Datadog (APM, monitors)`` gives Datadog and APM. A short form stays
    with its name: ``Model Context Protocol (MCP)``."""
    line = _LABEL.sub("", line, count=1) if _LABEL.match(line) else line
    for part in re.split(r"[,;|•·]\s*(?![^()]{0,200}\))|\s+/\s+", line):
        name, _, inside = part.partition("(")
        inside, _, rest = inside.partition(")")
        initials = "".join(word[0] for word in name.split())
        if inside and inside.strip().casefold() == initials.casefold():
            yield f"{name.strip()} ({inside.strip()})"
            continue
        yield name
        for more in re.split(r"[,;|•·]", inside):
            # One plain word says something about the skill and is none itself
            if canonical_skill(more.strip()) or not re.fullmatch(r"\s*[a-z]+\s*", more):
                yield more
        yield rest


def _skills(text: str, lines: list[str]) -> list[str]:
    """Known skills from anywhere, and what the skills section lists besides them."""
    found = {name.casefold(): name for name in extract_skills(text)}
    for line in _whole(lines):
        for part in _listed(line):
            name = part.strip(" .()")
            if part.endswith(")") and "(" in name:
                name += ")"
            if 1 < len(name) <= 40 and len(name.split()) <= 4:
                name = canonical_skill(name) or name
                found.setdefault(name.casefold(), name)
    return list(found.values())
