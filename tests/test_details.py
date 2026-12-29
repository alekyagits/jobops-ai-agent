"""From an uploaded resume to a profile with scored jobs (JOB-126)."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops import details, onboarding
from jobops.db.models import (
    BaseResume,
    ExperienceEntry,
    Onboarding,
    Posting,
    Prescore,
    Profile,
    User,
)
from jobops.details import NotReady, check, from_form, with_profile
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import WEB, ExperienceBank, ProfileError, sync_profiles
from jobops.resume_reading import Draft, read_details
from jobops.role_tailoring.prompts import ROLES
from jobops.settings import get_settings
from jobops.users import engine_for
from jobops.web.jobs import jobs_router

OWN = {"Sec-Fetch-Site": "same-origin"}
NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
TODAY = NOW.date()
EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"

RESUME = """Asha Example
DevOps Engineer
Hyderabad, India | asha@example.com | +91 00000 00000 | github.com/example
Professional Summary
Engineer who likes fast pipelines
and quiet nights.
WORK EXPERIENCE
Example Corp | DevOps Engineer | Jan 2025 - Present
• Cut the time of a CI pipeline from 14 to 6 minutes with caching
and parallel test jobs.
• Ran a Kubernetes cluster with Terraform for three teams.
Acme Widgets
Software Engineering Intern (06/2023 \u2013 12/2024)
• Built a FastAPI service on PostgreSQL.
Projects
Homelab | https://example.com/homelab
• Runs k3s with Argo CD.
Technical Skills:
Languages: Python, Go
Tools: k8s, Terraform, Example Tool
Education
B.Tech, Computer Science, Example University  2019 - 2023
CGPA: 8.2 of 10
Certifications
• Example Cloud Associate
Languages
English, Hindi
"""


def test_a_resume_is_read() -> None:
    found = read_details(RESUME, TODAY)
    assert (found["name"], found["location"]) == ("Asha Example", "Hyderabad")
    assert (found["email"], found["phone"]) == ("asha@example.com", "+91 00000 00000")
    assert found["links"] == ["https://github.com/example"]
    assert found["summary"] == "Engineer who likes fast pipelines and quiet nights."
    assert set(found["roles"]) == {"DevOps/SRE", "Software Engineer"}
    first, second = found["jobs"]
    assert (first["title"], first["company"]) == ("DevOps Engineer", "Example Corp")
    assert (first["start"], first["end"]) == ("2025-01", "")
    assert first["points"] == [
        "Cut the time of a CI pipeline from 14 to 6 minutes with caching and parallel test jobs.",
        "Ran a Kubernetes cluster with Terraform for three teams.",
    ]
    assert (second["title"], second["company"]) == ("Software Engineering Intern", "Acme Widgets")
    assert (second["start"], second["end"]) == ("2023-06", "2024-12")
    assert second["points"] == ["Built a FastAPI service on PostgreSQL."]
    # June 2023 until December 2026 is three and a half years
    assert (found["years_from"], found["years_to"]) == ("2", "6")
    assert found["projects"] == [
        {
            "name": "Homelab",
            "url": "https://example.com/homelab",
            "points": ["Runs k3s with Argo CD."],
        }
    ]
    assert {"Python", "Go", "Kubernetes", "Terraform", "Example Tool"} <= set(found["skills"])
    assert not {"k8s", "English", "Hindi"} & set(found["skills"])
    [school] = found["education"]
    assert school["degree"] == "B.Tech, Computer Science"
    assert school["school"] == "Example University"
    assert school["note"].startswith("CGPA: 8.2")
    assert found["certifications"] == ["Example Cloud Associate"]


#: As a PDF gives it whose points have lost their marks
NO_MARKS = """Asha Example
Professional Experience
Example Corp (Brand) | May 2023 - Present
DevOps Engineer (DevOps Lead, web platform)
Platform and reliability
Moved the web shop of the company to a new cluster without any time offline
(Mar 2026).
Changed the releases so that the second cluster is ready before the load-
balancer switches.
Moved a portal for customers to the shared platform with no change to public
URLs; wrote the plan.
Ran 112 releases in 12 months.
Cost and security
Own the costs of two accounts; built the plan for the next year from Cost
Explorer and presented it.
Technical Skills
Cloud: AWS (EC2, ALB, Example Queue), Docker, Terraform, Kubernetes, CloudFront,
Lambda
Delivery: Example Pipeline (components, runners, dry runs), Jenkins, Model Context
Protocol (MCP), Example Tool
Languages: Python, Bash
"""


def test_a_pdf_that_lost_the_marks_of_its_points() -> None:
    draft = read_details(NO_MARKS, TODAY)
    [job] = draft["jobs"]
    assert job["title"] == "DevOps Engineer (DevOps Lead, web platform)"
    assert job["company"] == "Example Corp (Brand)"
    assert job["points"] == [
        "Moved the web shop of the company to a new cluster without any time offline (Mar 2026).",
        "Changed the releases so that the second cluster is ready before the "
        "load-balancer switches.",
        "Moved a portal for customers to the shared platform with no change to public URLs; "
        "wrote the plan.",
        "Ran 112 releases in 12 months.",
        "Own the costs of two accounts; built the plan for the next year from Cost Explorer and "
        "presented it.",
    ]
    skills = set(draft["skills"])
    assert {"ALB", "Example Queue", "Example Pipeline", "dry runs", "Example Tool"} <= skills
    assert "Model Context Protocol (MCP)" in skills
    assert not skills & {"components", "runners", "Model Context", "Protocol", "MCP"}


def test_points_without_full_stops_stay_apart() -> None:
    lines = ["Built a service that is used by three teams", "Wrote runbooks", "Led two people"]
    text = "\n".join(["Experience", "Engineer | Example Corp | Jan 2025 - Present", *lines])
    assert read_details(text, TODAY)["jobs"][0]["points"] == lines


def test_a_heading_between_marked_points_is_no_point() -> None:
    lines = ["• Built a service.", "Cost and security", "• Cut the costs of", "two accounts."]
    text = "\n".join(["Experience", "Engineer | Example Corp | Jan 2025 - Present", *lines])
    points = read_details(text, TODAY)["jobs"][0]["points"]
    assert points == ["Built a service.", "Cut the costs of two accounts."]


def test_a_year_alone_does_not_name_a_month() -> None:
    text = "Experience\nEngineer, Example Corp, 2023 - 2025\nJan - May 2023 Tutor, Example School"
    first, second = read_details(text, TODAY)["jobs"]
    assert (first["start"], first["end"], first["said"]) == ("", "", "2023 - 2025")
    assert (second["start"], second["end"], second["said"]) == ("2023-01", "2023-05", "")


def test_dates_inside_a_point_do_not_start_a_job() -> None:
    text = """Experience
DevOps Engineer | Example Corp (Brand)
May 2023 \u2013 Present
• Moved the shop to new clusters with zero downtime. Cut monthly
production spend 73% (Feb\u2013Apr 2026) and retired 3 legacy clusters within 4 weeks.
• Kept the on-call rota
going from Jan 2025 to Mar 2025.
• Cut a build from 14 to 6 minutes.
Engineer (Intern), Acme Widgets (Jan 2022 - Dec 2022)
• Built a service.
"""
    first, second = read_details(text, TODAY)["jobs"]
    assert (first["title"], first["company"]) == ("DevOps Engineer", "Example Corp (Brand)")
    assert (first["start"], first["end"]) == ("2023-05", "")
    assert first["points"] == [
        "Moved the shop to new clusters with zero downtime. Cut monthly production spend 73% "
        "(Feb\u2013Apr 2026) and retired 3 legacy clusters within 4 weeks.",
        "Kept the on-call rota going from Jan 2025 to Mar 2025.",
        "Cut a build from 14 to 6 minutes.",
    ]
    assert (second["title"], second["company"]) == ("Engineer (Intern)", "Acme Widgets")
    assert second["points"] == ["Built a service."]


def test_a_resume_with_everything_on_one_line() -> None:
    text = """Asha Example
Frisco, TX (open to relocation) | asha@example.com
Projects
Outage model (in progress): Building a model that looks at a wide range of failure
scenarios to predict outages.
Homelab (contributor): Finds and ranks job posts. Added Terraform, Ansible and Argo
CD labs that run in GitHub Actions.
Certifications
Example Kubernetes Associate, Example Foundation | Example Cloud Associate
Education
Master\u2019s, Computer Systems: Example College | May 2023
Bachelor\u2019s, Science, Maths and Engineering: Example University | 2020
"""
    found = read_details(text, TODAY)
    assert found["location"] == "Frisco, TX"
    assert [(p["name"], p["points"]) for p in found["projects"]] == [
        ("Outage model (in progress)", ["Building a model that looks at a wide range of failure "
         "scenarios to predict outages."]),
        ("Homelab (contributor)", ["Finds and ranks job posts. Added Terraform, Ansible and Argo "
         "CD labs that run in GitHub Actions."]),
    ]  # fmt: skip
    assert found["certifications"] == [
        "Example Kubernetes Associate, Example Foundation",
        "Example Cloud Associate",
    ]
    first, second = found["education"]
    assert (first["degree"], first["school"]) == (
        "Master\u2019s, Computer Systems",
        "Example College",
    )
    assert (first["start"], first["end"]) == ("", "2023-05")
    assert second["degree"] == "Bachelor\u2019s, Science, Maths and Engineering"
    assert second["school"].startswith("Example University") and second["end"] == ""


def test_a_line_about_the_tools_is_not_a_project() -> None:
    text = "Projects\nHomelab\nTech: Python, k3s\nRuns three services."
    assert read_details(text, TODAY)["projects"][0]["name"] == "Homelab"


@pytest.mark.parametrize(
    "line",
    ["Engineer, Example Corp, Jan 2020 - Present", "Jan 2020 - Present, Engineer, Example Inc.",
     "Jan 2020 - Present at Example Corp as Engineer", "Engineer | eBay | Jan 2020 - Present",
     "eBay, Engineer, Jan 2020 - Present (full time)"],
)  # fmt: skip
def test_a_line_with_dates_starts_a_job(line: str) -> None:
    [job] = read_details(f"Experience\n{line}\n• Built a service.", TODAY)["jobs"]
    assert (job["start"], job["points"]) == ("2020-01", ["Built a service."])


@pytest.mark.parametrize(
    "text",
    ["", "\n\n", "one line", "Experience", "Experience\n2020 - 2021", "Skills\n,,;|", "•" * 5000,
     "Education\n2019 - 2023", "a " * 30_000, "Projects\n•\n•",
     "Jan - Present\nExperience\nJan - ", "Skills\n" + "(" * 58_000, "Skills\n" + "a,\n" * 9_000],
)  # fmt: skip
def test_odd_text_gives_a_draft(text: str) -> None:
    draft = read_details(text, TODAY)
    assert draft.keys() == from_form({}).keys()
    with pytest.raises(NotReady):
        check(draft, TODAY)


# --- checking ---------------------------------------------------------------------------


@pytest.fixture
def draft() -> Draft:
    return read_details(RESUME, TODAY)


@pytest.mark.parametrize(
    ("path", "value", "where"),
    [
        (("name",), "", "name"),
        (("roles",), [], "roles"),
        (("skills",), [], "skills"),
        (("email",), "asha at example", "email"),
        (("links",), ["not a link"], "links"),
        (("links",), ["javascript:alert(1)"], "links"),
        (("years_from",), "two", "years_from"),
        (("years_from",), "9", "years_to"),
        (("years_to",), "51", "years_to"),
        (("jobs", 0, "title"), "", "jobs-0-title"),
        (("jobs", 0, "company"), "", "jobs-0-company"),
        (("jobs", 0, "start"), "", "jobs-0-start"),
        (("jobs", 0, "start"), "Jan 2025", "jobs-0-start"),
        (("jobs", 0, "start"), "2027-01", "jobs-0-start"),
        (("jobs", 1, "end"), "2023-01", "jobs-1-end"),
        (("projects", 0, "name"), "", "projects-0-name"),
        (("projects", 0, "url"), "javascript:alert(1)", "projects-0-url"),
        (("education", 0, "school"), "", "education-0-school"),
        (("education", 0, "end"), "2023-13", "education-0-end"),
    ],
)
def test_a_mistake_is_shown_where_it_is(
    draft: Draft, path: tuple[Any, ...], value: Any, where: str
) -> None:
    place: Any = draft
    for step in path[:-1]:
        place = place[step]
    place[path[-1]] = value
    with pytest.raises(NotReady) as found:
        check(draft, TODAY)
    assert set(found.value.problems) == {where}


def test_what_is_confirmed_is_what_a_model_reads(draft: Draft) -> None:
    draft["jobs"][0]["points"] = ["Looked after a cluster."]
    text = check(draft, TODAY).text
    assert "Looked after a cluster." in text and "DevOps Engineer, Example Corp" in text
    assert "14 to 6" not in text  # the person removed it
    for private in ("asha@example.com", "00000", "github.com"):
        assert private not in text


def test_an_id_stays_with_its_text(draft: Draft) -> None:
    before = check(draft, TODAY).bank
    changed = deepcopy(draft)
    changed["jobs"].reverse()
    changed["jobs"][1]["points"][0] = "Something else."
    changed["skills"].remove("Go")
    after = check(changed, TODAY).bank

    def ids(bank: ExperienceBank) -> dict[str, str]:
        return {b.id: b.text for role in bank.roles for b in role.bullets}

    same = ids(before).keys() & ids(after).keys()
    assert len(same) == 2 and all(ids(before)[i] == ids(after)[i] for i in same)
    assert {s.id for s in after.skills} < {s.id for s in before.skills}


def test_the_same_thing_twice(draft: Draft) -> None:
    draft["jobs"][0]["points"] *= 2
    draft["skills"] += ["PYTHON"]
    bank = check(draft, TODAY).bank
    assert len(bank.roles[0].bullets) == 2
    assert [s.name for s in bank.skills if s.name.lower() == "python"] == ["Python"]
    draft["jobs"].append(deepcopy(draft["jobs"][0]))
    with pytest.raises(NotReady, match="listed twice"):
        check(draft, TODAY)


def test_a_form_has_limits() -> None:
    form = {f"jobs-{n}-title": ["x" * 5000] for n in range(100)}
    form |= {"jobs-0-points": ["\n".join(f"point {n}" for n in range(500))], "name": ["A\0\x1bB"]}
    form |= {"roles": ["DevOps/SRE", "Invented"], "unknown": ["x"], "jobs-1-other": ["x"]}
    draft = from_form(form)
    assert len(draft["jobs"]) == 20 and len(draft["jobs"][0]["points"]) == 60
    assert len(draft["jobs"][0]["title"]) == 300 and draft["name"] == "A B"
    assert draft["roles"] == ["DevOps/SRE"]
    assert "unknown" not in draft and "other" not in draft["jobs"][1]


# --- the page ---------------------------------------------------------------------------


class People:
    def __init__(self, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        self.engine, self.monkeypatch = engine, monkeypatch
        with Session(engine) as s:
            self.ids = {u.name: u.id for u in s.scalars(select(User))}

    def browser(self, name: str) -> TestClient:
        self.monkeypatch.setenv("JOBOPS_USER", name)
        get_settings.cache_clear()
        app = FastAPI()
        app.include_router(jobs_router(self.engine, clock=lambda: NOW))
        return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)

    def uploaded(self, name: str, text: str = RESUME) -> TestClient:
        """Someone who has done the first two steps."""
        engine, user_id = engine_for(self.engine, self.ids[name]), self.ids[name]
        places = onboarding.locations("india", ["Hyderabad"], ["remote", "hybrid"])
        onboarding.save_places(engine, user_id, "india", places, NOW)
        saved = onboarding.find(engine)
        assert saved is not None
        onboarding.save_resume(engine, saved, text, NOW)
        return self.browser(name)

    def profile(self, name: str) -> Profile | None:
        with Session(self.engine, expire_on_commit=False) as s:
            return s.scalars(select(Profile).where(Profile.user_id == self.ids[name])).one_or_none()

    def bank(self, name: str) -> dict[str, str]:
        with Session(self.engine) as s:
            query = select(ExperienceEntry.entry_id, ExperienceEntry.text).join(Profile)
            return {
                entry_id: text
                for entry_id, text in s.execute(query.where(Profile.user_id == self.ids[name]))
            }


@pytest.fixture
def people(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[People]:
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "SMTP_HOST", "SMTP_USER",
                 "SMTP_PASSWORD", "TARGET_LOCATIONS"):  # fmt: skip
        monkeypatch.setenv(f"JOBOPS_{name}", "")
    monkeypatch.setenv("JOBOPS_REGIONS", '["india"]')

    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(User).where(User.name.in_(["asha", "Bela B"])))
            s.execute(delete(Profile))
            s.execute(delete(Posting))
            s.commit()

    wipe()
    with Session(engine) as s:
        s.add_all([User(name="asha"), User(name="Bela B")])
        s.commit()
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id="1",
                company="Example Corp",
                title="Site Reliability Engineer",
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                description_text="Run Kubernetes with Terraform.",
                posted_at=NOW,
            )
        ],
    )
    yield People(engine, monkeypatch)
    wipe()
    get_settings.cache_clear()


def fields(page: str) -> dict[str, list[str]]:
    """What a browser would send for the check page."""
    page = page[page.index('action="/start/check"') :]
    found: dict[str, list[str]] = {}
    for tag in re.findall(r"<input[^>]*>", page):
        name = re.search(r'name="([^"]*)"', tag)
        value = re.search(r'value="([^"]*)"', tag)
        if name and (not re.search("checkbox|radio", tag) or " checked" in tag):
            found.setdefault(name[1], []).append(html.unescape(value[1] if value else ""))
    for name, text in re.findall(r'<textarea name="([^"]*)"[^>]*>\n(.*?)</textarea>', page, re.S):
        found[name] = [html.unescape(text)]
    return found


def test_from_the_resume_to_scored_jobs(people: People) -> None:
    client = people.uploaded("asha")
    assert 'href="/start/check"' in client.get("/start/resume").text
    page = client.get("/start/check").text
    assert "Step 3 of 3" in page and "DevOps Engineer" in page
    assert people.profile("asha") is None  # nothing is used before Confirm

    form = fields(page)
    form["jobs-0-points"] = ["Looked after a cluster.\r\n• Wrote runbooks."]
    done = client.post("/start/check", data=form | {"do": "confirm"})
    assert (done.status_code, done.headers["location"]) == (303, "/?profile=asha&confirmed=1")
    made = people.profile("asha")
    assert made is not None and (made.source_file, made.name) == (WEB, "Asha Example")
    assert (made.experience_min, made.experience_max) == (2, 6)
    assert made.locations[0] == {"city": "Hyderabad", "work_modes": ["remote", "hybrid"]}
    assert made.resume["email"] == "asha@example.com"
    texts = people.bank("asha").values()
    assert {"Looked after a cluster.", "Wrote runbooks.", "Homelab", "Terraform"} <= set(texts)
    assert not any("14 to 6" in text for text in texts)
    with Session(people.engine) as s:
        bases = s.scalars(select(BaseResume).where(BaseResume.profile_id == made.id)).all()
        assert {b.role for b in bases} == set(ROLES)
        assert all("Wrote runbooks." in b.text and "14 to 6" not in b.text for b in bases)
    jobs = client.get("/").text
    assert "Site Reliability Engineer" in jobs and "My details" in jobs


def test_a_draft_is_kept(people: People) -> None:
    client = people.uploaded("asha")
    form = fields(client.get("/start/check").text) | {"summary": ["My own words"]}
    added = client.post("/start/check", data=form | {"do": "add-jobs"})
    assert added.headers["location"] == "/start/check#jobs-2"
    page = client.get("/start/check").text
    assert "My own words" in page and 'id="jobs-2"' in page
    client.post("/start/check", data=fields(page) | {"do": "remove-jobs-0"})
    form = fields(client.get("/start/check").text)
    assert form["jobs-0-company"] == ["Acme Widgets"] and "jobs-2-title" not in form
    assert client.post("/start/check", data=form).headers["location"] == "/start/check?saved=1"
    assert people.profile("asha") is None
    # The empty job is no mistake; a new file starts again
    assert client.post("/start/check", data=form | {"do": "confirm"}).status_code == 303
    people.uploaded("asha")
    assert "My own words" not in client.get("/start/check").text


def test_mistakes_come_back_with_what_was_typed(people: People) -> None:
    client = people.uploaded("asha")
    form = fields(client.get("/start/check").text)
    form |= {"jobs-0-start": [""], "name": ["<script>alert(1)</script>"], "do": ["confirm"]}
    page = client.post("/start/check", data=form)
    assert page.status_code == 400 and "Add the month you started." in page.text
    assert "<script>alert" not in page.text and "&lt;script&gt;alert" in page.text
    assert people.profile("asha") is None
    for odd in ("remove-jobs-99", "remove-name-0", "add-name", "remove-jobs-x", "junk", ""):
        assert client.post("/start/check", data=form | {"do": odd}).status_code == 303
    assert client.post("/start/check", content=b"x" * 600_000).status_code == 413


def test_details_can_be_changed_later(people: People) -> None:
    client = people.uploaded("asha")
    form = fields(client.get("/start/check").text)
    client.post("/start/check", data=form | {"do": "confirm"})
    made, bank = people.profile("asha"), people.bank("asha")
    assert made is not None
    form["skills"] = ["Python\nRust"]
    client.post("/start/check", data=form | {"do": "save"})
    assert people.bank("asha") == bank  # only Confirm changes the profile
    places = {"region": "india", "place-india": ["Bengaluru"], "mode": ["onsite"]}
    assert client.post("/start", data=places).headers["location"] == "/start/check"
    client.post("/start/check", data=form | {"do": "confirm"})
    after = people.profile("asha")
    assert after is not None and after.id == made.id
    assert after.content_sha256 != made.content_sha256
    assert after.locations == [{"city": "Bengaluru", "work_modes": ["onsite"]}]
    changed = people.bank("asha")
    assert "Rust" in changed.values() and "Terraform" not in changed.values()
    assert all(bank[i] == text for i, text in changed.items() if i in bank)
    client.post("/start/forget")  # not a way to lose the details of a profile
    assert client.get("/start/check").status_code == 200


def test_two_clicks_make_one_profile(people: People) -> None:
    people.uploaded("asha")
    user_id = people.ids["asha"]
    engine = engine_for(people.engine, user_id)
    draft = read_details(RESUME, TODAY)

    def click(_: int) -> str:
        return details.confirm(engine, user_id, draft, NOW)

    with ThreadPoolExecutor(4) as pool:
        slugs = list(pool.map(click, range(4)))
    assert set(slugs) == {"asha"}
    assert people.profile("asha") is not None  # exactly one, or this raises


def test_nobody_reaches_the_details_of_another(people: People) -> None:
    asha = people.uploaded("asha")
    asha.post("/start/check", data=fields(asha.get("/start/check").text) | {"do": "confirm"})
    before = people.bank("asha")
    bela = people.browser("Bela B")
    assert bela.get("/start/check?profile=asha").headers["location"] == "/start"
    assert bela.post("/start/check", data={"do": "confirm"}).headers["location"] == "/start"
    bela = people.uploaded("Bela B", RESUME.replace("Asha", "Bela").replace("Homelab", "Garden"))
    page = bela.get("/start/check").text
    assert "Asha" not in page
    done = bela.post("/start/check", data=fields(page) | {"do": "confirm"})
    assert done.headers["location"] == "/?profile=bela-b&confirmed=1"
    assert people.bank("asha") == before and "Garden" not in before.values()
    # Past the pages, the database refuses too
    asha_id = people.ids["asha"]
    engine = engine_for(people.engine, people.ids["Bela B"])
    profile = people.profile("asha")
    assert profile is not None
    with Session(engine) as s:
        s.add(ExperienceEntry(profile_id=profile.id, entry_id="x", kind="skill", text="x"))
        with pytest.raises(Exception, match="row-level security"):
            s.flush()
    with Session(engine) as s:
        own = s.scalars(select(Profile)).one()
        own.user_id = asha_id
        with pytest.raises(Exception, match="row-level security"):
            s.flush()


def test_files_and_the_web_leave_each_other_alone(people: People, tmp_path: Path) -> None:
    file = tmp_path / "asha.yaml"
    source = EXAMPLE.read_text(encoding="utf-8")
    file.write_text(source.replace("id: example", "id: asha", 1), encoding="utf-8")
    # Bela has a file with Asha's name, so Asha's profile gets another one
    sync_profiles(people.engine, [file], "Bela B")
    client = people.uploaded("asha")
    form = fields(client.get("/start/check").text) | {"do": ["confirm"]}
    slug = f"asha-{people.ids['asha']}"
    assert (
        client.post("/start/check", data=form).headers["location"]
        == f"/?profile={slug}&confirmed=1"
    )
    # A file does not replace the details of a profile on the web
    file = file.rename(tmp_path / f"{slug}.yaml")
    file.write_text(source.replace("id: example", f"id: {slug}", 1), encoding="utf-8")
    with pytest.raises(ProfileError, match="kept on the web"):
        sync_profiles(people.engine, [file], "asha")


# --- a profile from a file (JOB-129) ----------------------------------------------------


def own_file(directory: Path, name: str = "asha") -> Path:
    """A profile file with what the page does not show, and one resume for a role."""
    data: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["profile"] |= {
        "id": name,
        "target_roles": ["AI Engineer", "Data Engineer", "Software Engineer"],
        "weights": {
            "role_fit": 40, "skills": 20, "experience": 20, "location": 15, "freshness": 5,
        },
    }  # fmt: skip
    data["resume"]["certifications"] = [
        {"name": "Example Cloud Associate", "issuer": "Example Org", "date": "2026-03"}
    ]
    data["base_resumes"] = {"devops": "own.docx"}
    document = Document()
    document.add_paragraph("My own DevOps resume")
    document.save(str(directory / "own.docx"))
    path = directory / f"{name}.yaml"
    path.write_text(json.dumps(data, default=str), encoding="utf-8")
    return path


def everything(people: People, name: str) -> dict[str, Any]:
    """All that a profile holds, without its home and times."""
    made = people.profile(name)
    assert made is not None
    with Session(people.engine) as s:
        entries = s.scalars(select(ExperienceEntry).where(ExperienceEntry.profile_id == made.id))
        bank = {
            e.entry_id: (e.kind, e.parent_entry_id, e.text, e.skills, e.metric, e.details)
            for e in entries
        }
        bases = {
            b.role: b.text
            for b in s.scalars(select(BaseResume).where(BaseResume.profile_id == made.id))
        }
    columns = [
        "id",
        "slug",
        "name",
        "target_roles",
        "experience_min",
        "experience_max",
        "locations",
        "hard_filters",
        "weights",
        "visa_sponsorship_needed",
        "resume",
    ]
    return {c: getattr(made, c) for c in columns} | {"bank": bank, "bases": bases}


def test_confirming_a_profile_from_a_file_loses_nothing(people: People, tmp_path: Path) -> None:
    sync_profiles(people.engine, [own_file(tmp_path)], "asha")
    before = everything(people, "asha")
    client = people.browser("asha")
    assert "My details" in client.get("/").text
    page = client.get("/start/check").text
    assert "come from your profile file" in page and "from your resume" not in page
    form = fields(page)
    assert form["other_roles"] == ["Data Engineer"]
    assert form["jobs-0-company"] == ["Acme Widgets (fictional)"]
    with Session(people.engine) as s:  # looking stores nothing
        assert s.scalar(select(func.count()).select_from(Onboarding)) == 0
    client.post("/start/check", data=form | {"do": "save"})
    made = people.profile("asha")
    assert made is not None and made.source_file == "asha.yaml"

    for _ in range(2):  # the second time it is a profile of the web
        form = fields(client.get("/start/check").text)
        done = client.post("/start/check", data=form | {"do": "confirm"})
        assert (done.status_code, done.headers["location"]) == (303, "/?profile=asha&confirmed=1")
        assert everything(people, "asha") == before
        made = people.profile("asha")
        assert made is not None and made.source_file == WEB
    assert before["bases"] == {"devops": "My own DevOps resume"}
    assert "come from your profile file" not in client.get("/start/check").text


def test_a_change_touches_only_what_it_is_about(people: People, tmp_path: Path) -> None:
    sync_profiles(people.engine, [own_file(tmp_path)], "asha")
    before = everything(people, "asha")
    client = people.browser("asha")
    form = fields(client.get("/start/check").text)
    form["jobs-0-title"] = ["Platform Intern"]
    form["skills"] = [form["skills"][0].replace("Kubernetes", "Nomad")]
    form["years_to"] = ["5"]
    client.post("/start/check", data=form | {"do": "confirm"})
    after = everything(people, "asha")
    assert "role-acme-intern" not in after["bank"] and "b-acme-ci" not in after["bank"]
    moved = [e for e in after["bank"].values() if e[2] == before["bank"]["b-acme-ci"][2]]
    [(_, _, _, skills, metric, _)] = moved  # a new entry, with the numbers of the old one
    assert (skills, metric) == before["bank"]["b-acme-ci"][3:5]
    assert after["bank"]["b-homelab-k8s"] == before["bank"]["b-homelab-k8s"]
    assert "s-kubernetes" not in after["bank"] and "s-python" in after["bank"]
    assert (after["experience_max"], after["id"]) == (5, before["id"])


def test_the_file_then_brings_only_the_resumes(people: People, tmp_path: Path) -> None:
    path = own_file(tmp_path)
    sync_profiles(people.engine, [path], "asha")
    client = people.browser("asha")
    form = fields(client.get("/start/check").text) | {"name": ["New Name"], "do": ["confirm"]}
    client.post("/start/check", data=form)
    before = everything(people, "asha")
    document = Document()
    document.add_paragraph("A newer resume")
    document.save(str(tmp_path / "own.docx"))
    report = sync_profiles(people.engine, [path], "asha")
    assert report.on_web == ["asha"]
    assert everything(people, "asha") == before | {"bases": {"devops": "A newer resume"}}


def test_places_and_a_resume_can_be_changed_too(people: People, tmp_path: Path) -> None:
    sync_profiles(people.engine, [own_file(tmp_path)], "asha")
    before = everything(people, "asha")
    client = people.browser("asha")
    page = client.get("/start").text
    assert re.search(r'value="Hyderabad"[^>]* checked', page)
    assert client.get("/start/resume").status_code == 200
    places = {"region": "india", "place-india": ["Bengaluru"], "mode": ["onsite"]}
    assert client.post("/start", data=places).headers["location"] == "/start/check"
    assert everything(people, "asha") == before
    form = fields(client.get("/start/check").text)
    client.post("/start/check", data=form | {"do": "confirm"})
    after = everything(people, "asha")
    places_now = [{"city": "Bengaluru", "work_modes": ["onsite"]}]
    assert after == before | {"locations": places_now}


def test_a_new_resume_adds_to_the_profile(people: People, tmp_path: Path) -> None:
    sync_profiles(people.engine, [own_file(tmp_path)], "asha")
    client = people.browser("asha")
    document = Document()
    for line in RESUME.splitlines():
        document.add_paragraph(line)
    document.save(str(tmp_path / "new.docx"))
    file = {"resume": ("new.docx", (tmp_path / "new.docx").read_bytes())}
    with Session(people.engine) as s:  # synced before today, on the clock of the app
        s.execute(update(Profile).values(synced_at=datetime(2026, 1, 1, tzinfo=UTC)))
        s.commit()
    before = everything(people, "asha")
    done = client.post("/start/resume", files=file)
    assert done.headers["location"] == "/start/check?uploaded=1"
    page = client.get("/start/check?uploaded=1").text
    assert "Your resume is uploaded." in page and "Step 3 of 3" in page
    assert "Not in use yet." in page and everything(people, "asha") == before
    assert "so that stayed: " in page and "3 points of your work" in page
    assert "Your resume is uploaded." not in client.get("/start/check").text

    done = client.post("/start/check", data=fields(page) | {"do": "confirm"})
    assert "Your details are saved." in client.get(done.headers["location"]).text
    page = client.get("/start/check").text
    assert "Not in use yet." not in page and "Step 3 of 3" not in page
    after = everything(people, "asha")
    # What the person looks for is as it was, and nothing of their work is gone
    same = ("target_roles", "experience_min", "experience_max", "visa_sponsorship_needed")
    assert all(after[k] == before[k] for k in same)
    texts = {e[2] for e in after["bank"].values()}
    assert {e[2] for e in before["bank"].values()} <= texts
    assert "Built a FastAPI service on PostgreSQL." in texts and "DevOps Engineer" in texts


def test_points_in_other_words_are_shown_to_choose_from(people: People) -> None:
    client = people.uploaded("asha")
    form = fields(client.get("/start/check").text)
    old = [
        "Repaired a CI defect that reported failed Helm releases as successful. Added checks.",
        "Improved the resilience of 5 services by tuning requests, autoscaling and limits.",
    ]
    new = [
        "Fixed a release defect that reported failed Helm releases as successful.",
        "Tuned requests, limits and autoscaling for 5 services.",
    ]
    form["jobs-0-points"] = ["\n".join([*new, *old])]
    client.post("/start/check", data=form | {"do": "confirm"})
    page = client.get("/start/check").text  # also for what is confirmed already
    assert "2 pairs of points may say the same" in page
    values = re.findall(r'type="radio" name="(same-\d)" value="([^"]+)"', page)
    assert [name for name, _ in values] == ["same-0"] * 3 + ["same-1"] * 3
    form = fields(page)
    assert not any(name.startswith("same") for name in form)  # nothing is picked for them

    picked = {"same-0": values[1][1], "same-1": values[5][1]}  # the old one; both
    client.post("/start/check", data=form | picked | {"do": "save"})
    page = client.get("/start/check").text
    assert "may say the same" not in page
    assert fields(page)["jobs-0-points"] == ["\n".join([new[1], *old])]
    client.post("/start/check", data=fields(page) | {"do": "confirm"})
    texts = set(people.bank("asha").values())
    assert new[0] not in texts and {new[1], *old} <= texts
    assert "may say the same" not in client.get("/start/check").text  # "both" is remembered


def test_a_point_with_other_numbers_is_not_dropped() -> None:
    old, new = from_form({}), from_form({})
    job = {
        "title": "Engineer",
        "company": "Example Corp",
        "start": "2024-01",
        "end": "",
        "said": "",
    }
    texts = [f"Cut the time of a build from 14 to {n} minutes." for n in (6, 8)]
    old["jobs"], new["jobs"] = ([job | {"points": [text]}] for text in texts)
    assert with_profile(new, old)[0]["jobs"][0]["points"] == [texts[1], texts[0]]


def test_a_new_resume_and_the_profile_are_put_together() -> None:
    def job(company: str, start: str, *points: str) -> dict[str, Any]:
        more = {"title": "Engineer", "end": "", "said": ""}
        return more | {"company": company, "start": start, "points": list(points)}

    old: dict[str, Any] = from_form({}) | {
        "name": "Asha Example",
        "roles": ["Data Engineer"],
        "sponsorship": True,
        "years_to": "4",
        "email": "asha@example.com",
        "links": ["https://github.com/example/"],
        "skills": ["Kubernetes", "Redis"],
        "jobs": [
            job(
                "Example Corp (Brand)",
                "2024-01",
                "Cut a build from 14 to 6 minutes.",
                "Led a team.",
            ),
            job("Acme Widgets", "2020-01", "Built a service."),
        ],
        "projects": [{"name": "Homelab", "url": "https://example.com", "points": ["Runs k3s."]}],
    }
    new: dict[str, Any] = from_form({}) | {
        "name": "ASHA",
        "roles": ["DevOps/SRE"],
        "years_to": "9",
        "summary": "New words.",
        "links": ["http://www.github.com/example"],
        "skills": ["k8s", "Go"],
        "jobs": [
            job("Example Corp", "2024-01", "Cut a build from 14 to 6 minutes", "Moved a shop.")
        ],
    }
    draft, kept = with_profile(new, old)
    assert kept == ["1 skill", "1 point of your work", "1 job", "1 project"]
    assert (draft["name"], draft["roles"], draft["years_to"]) == (
        "Asha Example",
        ["Data Engineer"],
        "4",
    )
    assert draft["sponsorship"] is True and draft["summary"] == "New words."
    assert (draft["email"], draft["links"]) == ("asha@example.com", new["links"])
    assert draft["skills"] == ["k8s", "Go", "Redis"]
    papers = [{"certifications": [x]} for x in ("Example Associate, Org", "Org Example Associate")]
    assert with_profile(new | papers[0], old | papers[1])[0]["certifications"] == [
        "Example Associate, Org"
    ]
    first, second = draft["jobs"]
    assert first["company"] == "Example Corp (Brand)"
    assert first["points"] == ["Cut a build from 14 to 6 minutes", "Moved a shop.", "Led a team."]
    assert (second, draft["projects"]) == (old["jobs"][1], old["projects"])
    assert with_profile(old, old) == (old, [])  # and the originals were not changed
    assert len(new["jobs"]) == 1


def test_only_a_clear_choice_opens(people: People, tmp_path: Path) -> None:
    """Two profiles from files stay in their files, and the fake example is nobody's."""
    sync_profiles(people.engine, [EXAMPLE], "asha")
    client = people.browser("asha")
    assert "My details" not in client.get("/").text
    assert client.get("/start/check").headers["location"] == "/"
    sync_profiles(people.engine, [own_file(tmp_path)], "asha")
    assert "My details" in client.get("/?profile=asha").text
    assert "My details" not in client.get("/?profile=example").text
    sync_profiles(people.engine, [own_file(tmp_path, "asha-two")], "asha")
    assert "My details" not in client.get("/?profile=asha").text
    assert client.post("/start/check", data={"do": "confirm"}).headers["location"] == "/"
    assert people.browser("Bela B").get("/start/check").headers["location"] == "/start"


def test_a_profile_is_kept_when_scoring_fails(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **more: object) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr("jobops.web.start.score_stale", broken)
    client = people.uploaded("asha")
    form = fields(client.get("/start/check").text) | {"do": ["confirm"]}
    assert client.post("/start/check", data=form).status_code == 303
    assert people.profile("asha") is not None
    with Session(people.engine) as s:
        assert s.scalar(select(func.count()).select_from(Prescore)) == 0


def test_a_form_of_another_website_is_refused(people: People) -> None:
    client = people.uploaded("asha")
    other = {"Sec-Fetch-Site": "cross-site"}
    assert client.post("/start/check", data={"do": "confirm"}, headers=other).status_code == 403


def test_the_date_of_a_draft_counts(draft: Draft) -> None:
    with pytest.raises(NotReady):
        check(draft, date(2024, 1, 1))


def test_the_visa_setting_is_only_for_the_us(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = people.uploaded("asha")
    assert 'name="sponsorship"' not in client.get("/start/check").text

    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    get_settings.cache_clear()
    places = onboarding.locations("us", ["United States"], ["remote"])
    engine = engine_for(people.engine, people.ids["asha"])
    onboarding.save_places(engine, people.ids["asha"], "us", places, NOW)
    form = fields(client.get("/start/check").text)
    assert "sponsorship" not in form  # nobody is assumed to need a visa
    client.post("/start/check", data=form | {"do": "confirm"})
    made = people.profile("asha")
    assert made is not None and not made.visa_sponsorship_needed

    client.post("/start/check", data=form | {"sponsorship": "on", "do": "confirm"})
    changed = people.profile("asha")
    assert changed is not None and changed.visa_sponsorship_needed
    assert changed.content_sha256 != made.content_sha256
    again = fields(client.get("/start/check").text)
    assert "sponsorship" in again  # still ticked
    client.post("/start/check", data=form | {"do": "confirm"})
    last = people.profile("asha")
    assert last is not None and not last.visa_sponsorship_needed
