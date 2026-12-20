"""Searching the job list by tool or service (JOB-84)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Posting, Prescore, Profile
from jobops.decisions import decide
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.scoring.prescore import score_stale
from jobops.web.jobs import jobs_router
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
    # one skill can be taken off; "any" means nothing for the last one
    assert (
        'href="/?profile=example&amp;days=7&amp;skills=Terraform" '
        'aria-label="Kubernetes: remove this filter"'
    ) in html
    partial = client.get("/?skills=k8s,Terraform&match=any&score=", headers=HTMX)
    pushed = "/?profile=example&skills=Kubernetes%2CTerraform&match=any"
    assert partial.headers["HX-Push-Url"] == pushed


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
    assert jobs() == 1
    with Session(db) as s:
        old = NOW - timedelta(days=61)
        s.execute(update(Posting).where(Posting.title == TERRAFORM).values(posted_at=old))
        s.commit()
    assert jobs() == 0


def test_suggestions_are_for_this_computer_only(client: TestClient) -> None:
    assert client.get("/skills/suggest?q=a&profile=nobody").status_code == 404
    resp = client.get("/skills/suggest?q=a", headers={"Host": "evil.example.com"})
    assert resp.status_code == client.get("/", headers={"Host": "evil.example.com"}).status_code
    assert resp.status_code >= 400
