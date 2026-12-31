"""Searching the job list by tool or service (JOB-84)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Application, Posting, Prescore, Profile
from jobops.decisions import decide
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.scoring.card import Fit
from jobops.scoring.prescore import score_stale
from jobops.web.jobs import jobs_router, skill_line
from test_job_list import EXAMPLE, HTMX, NOW, posting, titles

BOTH, TERRAFORM, K8S, NEITHER = "Both", "Only Terraform", "Only k8s", "Neither"
TEXTS = {
    BOTH: "Terraform and Kubernetes on Linux",
    TERRAFORM: "Terraform, C++",
    K8S: "k8s, Linux",
    NEITHER: "People and go-to plans at Google, Linux",
}


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    """Four jobs. The one with both skills has the lowest score: 40, 70, 60, 90."""

    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(Application))  # a saved job is not deleted
            s.execute(delete(Posting))
            s.execute(delete(Profile))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    store_postings(engine, [posting(t, 1, description_text=text) for t, text in TEXTS.items()])
    score_stale(engine, now=NOW)
    with Session(engine) as s:
        for title, total in zip(TEXTS, (40, 70, 60, 90), strict=True):
            ids = select(Posting.id).where(Posting.title == title)
            s.execute(update(Prescore).where(Prescore.posting_id.in_(ids)).values(total=total))
        s.commit()
    yield engine
    wipe()


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("skills=Terraform", [TERRAFORM, BOTH]),
        ("skills=Terraform,Kubernetes", [BOTH]),
        ("skills=Terraform,Kubernetes&match=all", [BOTH]),
        ("skills=Terraform,Kubernetes&match=nonsense", [BOTH]),
        ("skills=Terraform,Kubernetes&match=any", [BOTH, TERRAFORM, K8S]),  # matches, then score
        ("skills=terraform,k8s", [BOTH]),  # any spelling
        ("skills=Terraform,Terraform", [TERRAFORM, BOTH]),
        ("skills=C%2B%2B", [TERRAFORM]),
        ("skills=Kafka", []),
        ("skills=Nonsense", [NEITHER, TERRAFORM, K8S, BOTH]),  # unknown: as if not asked
        ("skills=Terraform'); DROP TABLE posting;--", [NEITHER, TERRAFORM, K8S, BOTH]),
        ("skills=Terraform&score=60", [TERRAFORM]),
        ("skills=Terraform,Kubernetes&match=any&score=60", [TERRAFORM, K8S]),
        ("skills=Terraform&city=Bengaluru", []),
    ],
)
def test_the_skill_filter(client: TestClient, query: str, expected: list[str]) -> None:
    assert titles(client.get(f"/?{query}").text) == expected


def test_a_chosen_sort_goes_before_the_number_of_matches(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        s.execute(update(Posting).where(Posting.title == K8S).values(posted_at=NOW))
        s.commit()
    html = client.get("/?skills=Terraform,Kubernetes&match=any&sort=newest").text
    assert titles(html) == [K8S, TERRAFORM, BOTH]


def test_the_search_stays_in_every_address(client: TestClient) -> None:
    html = client.get("/?skills=k8s,Terraform&match=any&days=7").text
    kept = "skills=Kubernetes%2CTerraform&amp;match=any"
    assert f"?profile=example&amp;days=7&amp;{kept}" in html  # a job's link
    # another filter of the form keeps it
    assert '<input type="hidden" name="skills" value="Kubernetes,Terraform">' in html
    assert '<input type="hidden" name="match" value="any">' in html
    assert "most matches first" in html
    assert "Filters:" in html and "Kubernetes: remove this filter" not in html  # only once
    # one skill can be taken off; "any" means nothing for the last one
    assert (
        'href="/?profile=example&amp;days=7&amp;skills=Terraform" '
        'hx-get="/?profile=example&amp;days=7&amp;skills=Terraform" '
        'aria-label="Kubernetes: remove from the search"'
    ) in html
    partial = client.get("/?skills=k8s,Terraform&match=any&score=", headers=HTMX)
    pushed = "/?profile=example&skills=Kubernetes%2CTerraform&match=any"
    assert partial.headers["HX-Push-Url"] == pushed


def counted(html: str) -> str:
    text = re.search(r'<p class="count">(.*?) \u00b7', html, re.DOTALL)
    assert text
    return " ".join(re.sub(r"<[^>]+>", "", text[1]).split())


def test_the_count_says_what_was_searched(client: TestClient) -> None:
    for query, text in {
        "skills=Terraform,k8s": "1 job matches Terraform + Kubernetes",
        "skills=Terraform,k8s&match=any": "3 jobs match Terraform or Kubernetes",
        "skills=Terraform": "2 jobs match Terraform",
        "": "4 open jobs from the last 60 days",
    }.items():
        assert counted(client.get(f"/?{query}").text) == text


def test_the_switch_needs_two_skills(client: TestClient) -> None:
    assert 'id="match-any"' not in client.get("/?skills=Terraform").text
    both = "/?profile=example&amp;skills=Terraform%2CKubernetes"
    html = client.get("/?skills=Terraform,k8s").text
    assert f'hx-get="{both}" aria-current="true">Match all' in html
    assert f'hx-get="{both}&amp;match=any">Match any' in html


def test_jobs_show_the_matched_skills_first(client: TestClient) -> None:
    html = client.get("/?skills=Terraform,k8s&match=any").text
    assert re.findall(r'<li class="\w+ searched">.*?([^<>]+)</li>', html) == [
        "Terraform", "Kubernetes",  # the job with both
        "Terraform",
        "Kubernetes",
    ]  # fmt: skip
    assert " searched" not in client.get("/").text


def test_a_row_shows_some_skills_and_counts_them_all() -> None:
    fit = Fit(
        matched=("Agile", "AWS", "Docker", "Linux", "Python", "Terraform"),
        missing=("Go", "Kafka", "Scala"),
        experience=None,
    )
    named = (
        "Terraform",
        "Python",
        "Docker",
        "AWS",
        "Linux",
        "Kafka",
        "Go",
        "Scala",
        "Redis",
        "Agile",
    )
    line = skill_line(fit, named, ())
    assert [(c.name, c.kind) for c in line.chips] == [
        ("Terraform", "have"), ("Python", "have"), ("Docker", "have"),
        ("Kafka", "lacking"), ("Go", "lacking"),
    ]  # fmt: skip
    assert line.rest == ["AWS", "Linux", "Agile", "Scala"]  # ways of working come last
    assert (line.matched, line.total) == (6, 9)
    # What was searched for comes first, and is not shown twice. A skill of the posting that the
    # score did not count is neither ticked nor missing.
    asked = skill_line(fit, named, ("Redis", "Scala", "Linux", "Rust"))
    assert [(c.name, c.kind) for c in asked.chips if c.searched] == [
        ("Redis", "named"), ("Scala", "lacking"), ("Linux", "have")
    ]  # fmt: skip
    assert len({c.name for c in asked.chips}) == len(asked.chips) == 5


def test_a_row_says_which_skills_are_missing_in_words(db: Engine, client: TestClient) -> None:
    store_postings(
        db,
        [
            posting(
                "Many",
                1,
                external_id="many",
                description_text="Terraform and Kafka",
                skills=("Kafka", "Terraform"),
            )
        ],
    )
    score_stale(db, now=NOW)
    html = client.get("/?skills=Terraform,Kafka").text
    assert titles(html) == ["Many"]
    assert re.search(r"(You have |Missing: )</span>Kafka", html)
    assert re.search(r'<li class="tally"[^>]*>\d of 2 skills', html)


def test_a_button_in_the_list_keeps_the_skills_on_the_row(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        key = s.scalars(select(Posting.id).where(Posting.title == BOTH)).one()
    resp = client.post(
        f"/jobs/{key}/save?skills=Terraform&view=row", headers=HTMX | {"Origin": "http://127.0.0.1"}
    )
    assert resp.status_code == 200
    assert ' searched">' in resp.text


def test_a_search_without_jobs_offers_a_way_out(client: TestClient) -> None:
    html = client.get("/?skills=Terraform,Kafka").text
    assert "No jobs need all of these skills</p>" in html
    assert ">Switch to Match any</a>" in html
    assert 'hx-get="/?profile=example&amp;skills=Terraform">Remove Kafka</a>' in html
    html = client.get("/?skills=Redis,Kafka&match=any&days=7").text
    assert "No jobs need any of these skills with your other filters" in html
    assert "Switch to Match any" not in html
    assert "No jobs need this skill</p>" in client.get("/?skills=Kafka").text


def test_the_bar_works_without_javascript(client: TestClient) -> None:
    html = client.get("/?skills=Terraform").text
    assert 'role="combobox"' in html and 'name="skills" form="filters"' in html
    # the form then sends the chosen skill, and what was typed
    assert titles(client.get("/?skills=Terraform&match=&skills=k8s").text) == [BOTH]
    assert titles(client.get("/?skills=&match=&skills=").text) == [NEITHER, TERRAFORM, K8S, BOTH]


def test_suggestions(client: TestClient) -> None:
    def ask(text: str) -> list[dict[str, object]]:
        resp = client.get("/skills/suggest", params={"q": text})
        assert resp.status_code == 200
        return resp.json()

    assert ask("ter")[0] == {
        "skill": "Terraform",
        "category": "Infrastructure as code",
        "jobs": 2,
    }
    assert [s["skill"] for s in ask("K8S")] == ["Kubernetes"]
    assert [s["skill"] for s in ask("eks")] == ["Amazon EKS", "Kubernetes"]
    assert ask("c")[0]["skill"] == "C"  # named exactly, though other skills have more jobs
    assert len(ask("a")) == 8
    # Linux has 3 jobs, but is only there for "Red Hat Enterprise Linux"
    assert [s["skill"] for s in ask("ter")][:2] == ["Terraform", "Linux"]
    assert [s["jobs"] for s in ask("ter")][1:] == [3, 0, 0, 0, 0][: len(ask("ter")) - 1]
    assert ask("") == ask("  ") == ask("%") == ask("no such tool") == []


def test_suggestions_count_the_jobs_the_list_shows(db: Engine, client: TestClient) -> None:
    def jobs() -> object:
        return client.get("/skills/suggest?q=terraform").json()[0]["jobs"]

    assert jobs() == 2
    with Session(db) as s:
        profile = s.scalars(select(Profile.id)).one()
        both = s.scalars(select(Posting.id).where(Posting.title == BOTH)).one()
    decide(db, profile, both, "skip", NOW)
    assert jobs() == 2  # the list counts a skipped job too
    with Session(db) as s:
        old = NOW - timedelta(days=61)
        s.execute(update(Posting).where(Posting.title == TERRAFORM).values(posted_at=old))
        s.commit()
    assert jobs() == 1


def test_suggestions_are_for_this_computer_only(client: TestClient) -> None:
    assert client.get("/skills/suggest?q=a&profile=nobody").status_code == 404
    resp = client.get("/skills/suggest?q=a", headers={"Host": "evil.example.com"})
    assert resp.status_code == client.get("/", headers={"Host": "evil.example.com"}).status_code
    assert resp.status_code >= 400
