"""The ranked job list (JOB-45) and the job card (JOB-46)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import AgentScore, Posting, PostingSource, Prescore, Profile, User
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.scoring import listed
from jobops.scoring.card import experience_match
from jobops.scoring.prescore import score_stale
from jobops.scoring.rules import is_role
from jobops.settings import INDIA
from jobops.web import jobs
from jobops.web.companies import COMPANY_TONES, company_tone
from jobops.web.jobs import (
    PICK_SCORE,
    days_ago,
    freshness,
    greeting,
    jobs_router,
    score_text,
    score_tier,
    web_link,
    years,
)

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
HTMX = {"HX-Request": "true"}

SRE = "Site Reliability Engineer"
BACKEND = "Backend Engineer"
QA = "QA Automation Engineer"
SALES = "Sales Engineer"


def posting(title: str, score_days: int, **overrides: object) -> NormalizedPosting:
    fields: dict[str, object] = {
        "source": "greenhouse",
        "external_id": title,
        "company": "Example Corp",
        "title": title,
        "locations": ("Hyderabad, India",),
        "work_mode": "hybrid",
        "apply_url": "https://boards.example.com/1",
        "posted_at": NOW - timedelta(days=score_days),
    }
    return NormalizedPosting.model_validate(fields | overrides)


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    """Four postings with known pre-scores: SRE 80, backend 70, QA 60, sales 10."""

    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(Profile))  # with what was decided about the postings
            s.execute(delete(Posting))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    store_postings(
        engine,
        [
            posting(SRE, 0, experience_min=2.0, experience_max=4.0),
            posting(BACKEND, 5, locations=("Bengaluru, India",), work_mode="onsite"),
            posting(QA, 10, locations=("Remote, India",), work_mode="remote"),
            posting(SALES, 60, work_mode="unknown"),
        ],
    )
    score_stale(engine, now=NOW)
    with Session(engine) as s:
        for title, total in {SRE: 80, BACKEND: 70, QA: 60, SALES: 10}.items():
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


def titles(html: str) -> list[str]:
    return re.findall(r"<h2>(?:<a [^>]*>)?([^<]+)", html)


def agent_score(engine: Engine, title: str, total: float, profile: str = "example") -> None:
    names = ("role_fit", "skills", "experience", "location", "freshness")
    parts = dict.fromkeys(names, 0.0) | {"role_fit": 27.0}
    with Session(engine) as s:
        s.add(
            AgentScore(
                posting_id=s.scalars(select(Posting.id).where(Posting.title == title)).one(),
                profile_id=s.scalars(select(Profile.id).where(Profile.slug == profile)).one(),
                total=total,
                **parts,
                why="Close to <b>the</b> target.",
                details={n: {"rating": 90, "note": f"note on {n}"} for n in names},
                matched_skills=["Python"],
                missing_skills=["Terraform"],
                scored_at=NOW - timedelta(days=2),
                agent="test-agent",
                model="test-model",
                inputs_sha256="0" * 64,
            )
        )
        s.commit()


def test_jobs_are_ranked_by_pre_score(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert titles(resp.text) == [SRE, BACKEND, QA, SALES]
    assert "<b>4</b> open jobs" in resp.text


def test_the_agent_score_replaces_the_pre_score_up_or_down(db: Engine, client: TestClient) -> None:
    agent_score(db, SRE, 65.5)
    agent_score(db, SALES, 90)
    html = client.get("/").text
    assert titles(html) == [SALES, BACKEND, SRE, QA]
    assert re.findall(r"<strong>([\d.]+)</strong>", html) == ["90", "70", "65.5", "60"]
    assert re.findall(r'class="by[^>]*>([^<]+)', html) == [
        "Agent", "Pre-score", "Agent", "Pre-score"
    ]  # fmt: skip
    # the score filter uses the same final score
    assert titles(client.get("/?score=70").text) == [SALES, BACKEND]


def test_another_profiles_agent_score_does_not_count(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        s.add(
            Profile(
                user_id=s.scalars(select(User.id)).one(),
                slug="other",
                name="Other",
                target_roles=[],
                experience_min=0,
                experience_max=1,
                locations=[],
                source_file="other.yaml",
                content_sha256="0" * 64,
            )
        )
        s.commit()
    agent_score(db, SALES, 99, profile="other")
    html = client.get("/?profile=example").text
    assert titles(html) == [SRE, BACKEND, QA, SALES]
    assert "No scored jobs from the last 60 days yet" in client.get("/?profile=other").text
    # two profiles: both are linked, and the fake one is not the default
    assert 'href="/?profile=example"' in html
    assert "<p>Jobs for other</p>" in client.get("/").text


def test_closed_postings_are_hidden(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        s.execute(update(Posting).where(Posting.title == SRE).values(status="closed"))
        s.commit()
    html = client.get("/").text
    assert SRE not in titles(html)
    assert "<b>3</b> open jobs" in html


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("role=DevOps/SRE", [SRE]),
        ("role=Software+Engineer", [BACKEND]),
        ("role=Automation+Engineer", [QA]),
        ("city=Hyderabad", [SRE, SALES]),
        ("city=Bengaluru", [BACKEND]),
        ("city=India", [QA]),
        ("mode=onsite", [BACKEND]),
        ("mode=unknown", [SALES]),
        ("score=60", [SRE, BACKEND, QA]),
        ("days=1", [SRE]),
        ("days=7", [SRE, BACKEND]),
        ("city=Hyderabad&score=50&days=30", [SRE]),
        ("role=&city=&mode=&score=&days=", [SRE, BACKEND, QA, SALES]),
        ("role=Chef&city=Paris&mode=x&score=1e9&days=-1", [SRE, BACKEND, QA, SALES]),
    ],
)
def test_filters(client: TestClient, query: str, expected: list[str]) -> None:
    assert titles(client.get(f"/?{query}").text) == expected


def test_dba_is_a_role_of_its_own(db: Engine, client: TestClient) -> None:
    assert '<option value="DBA"' not in client.get("/").text  # only a profile's own roles
    with Session(db) as s:
        s.execute(update(Posting).where(Posting.title == BACKEND).values(title="Database Engineer"))
        s.execute(update(Profile).values(target_roles=["Software Engineer", "DBA"]))
        s.commit()
    html = client.get("/?role=DBA").text
    assert titles(html) == ["Database Engineer"]
    assert '<option value="DBA" selected' in html
    assert titles(client.get("/?role=Software+Engineer").text) == []


@pytest.mark.parametrize(
    ("chosen", "expected"),
    [
        ("0", []),
        ("1", []),
        ("2", [SRE]),  # asks for 2-4
        ("4", [SRE, QA]),  # QA asks for 3+
        ("5", [QA]),
        ("unknown", [BACKEND, SALES]),
        ("99", [SRE, BACKEND, QA, SALES]),
    ],
)
def test_the_experience_filter(
    db: Engine, client: TestClient, chosen: str, expected: list[str]
) -> None:
    with Session(db) as s:
        s.execute(update(Posting).where(Posting.title == QA).values(experience_min=3))
        s.commit()
    assert titles(client.get(f"/?experience={chosen}").text) == expected


def test_up_to_some_years_suits_a_fresher(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        s.execute(update(Posting).where(Posting.title == QA).values(experience_max=1))
        s.commit()
    assert titles(client.get("/?experience=0").text) == [QA]
    html = client.get("/?experience=2").text
    assert titles(html) == [SRE]
    assert 'aria-label="Experience: 2 years: remove this filter"' in html


def test_sorting(db: Engine, client: TestClient) -> None:
    for title, company, days in ((SRE, "zeta", 5), (BACKEND, "Beta", 1), (QA, "alpha", 9)):
        with Session(db) as s:
            s.execute(
                update(Posting)
                .where(Posting.title == title)
                .values(company_name=company, posted_at=NOW - timedelta(days=days))
            )
            s.execute(update(Posting).where(Posting.title == SALES).values(status="closed"))
            s.commit()
    assert titles(client.get("/?sort=newest").text) == [BACKEND, SRE, QA]
    assert titles(client.get("/?sort=company").text) == [QA, BACKEND, SRE]  # in any case
    assert titles(client.get("/?sort=company&score=70").text) == [BACKEND, SRE]
    best = titles(client.get("/").text)
    assert titles(client.get("/?sort=nonsense").text) == best == [SRE, BACKEND, QA]


def test_each_filter_in_use_can_be_taken_off(client: TestClient) -> None:
    html = client.get("/?mode=unknown&score=60&days=3&sort=company&page=2").text
    chips = re.findall(r'<a href="([^"]+)" aria-label="([^"]+): remove this filter"', html)
    start = "/?profile=example&amp;"
    assert chips == [
        (f"{start}score=60&amp;days=3&amp;sort=company", "Work mode not stated"),
        (f"{start}mode=unknown&amp;days=3&amp;sort=company", "Score 60+"),
        (f"{start}mode=unknown&amp;score=60&amp;sort=company", "Posted: last 3 days"),
    ]
    assert "Active:" not in client.get("/?sort=company").text


def test_old_postings_are_hidden_but_kept(
    db: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(db) as s:
        s.execute(
            update(Posting).where(Posting.title == SRE).values(posted_at=NOW - timedelta(days=61))
        )
        s.commit()
    html = client.get("/").text
    assert titles(html) == [BACKEND, QA, SALES]
    assert "<b>3</b> open jobs from the last 60 days" in html

    monkeypatch.setattr(listed, "max_age_days", lambda: 90)  # nothing was deleted
    assert titles(client.get("/").text) == [SRE, BACKEND, QA, SALES]


def test_a_posting_without_a_date_counts_from_when_it_was_first_seen(
    db: Engine, client: TestClient
) -> None:
    for days, shown in ((10, True), (61, False)):
        with Session(db) as s:
            seen = NOW - timedelta(days=days)
            s.execute(
                update(Posting)
                .where(Posting.title == SRE)
                .values(posted_at=None, first_seen_at=seen)
            )
            s.commit()
        assert (SRE in titles(client.get("/").text)) is shown


def test_the_form_keeps_what_was_chosen(client: TestClient) -> None:
    html = client.get("/?role=DevOps/SRE&score=60").text
    # each job has a list of its own for the length of the resume
    chosen = re.findall(r'<option value="([^"]+)" selected>', html.split('name="pages"')[0])
    assert chosen == ["DevOps/SRE", "60"]


def test_no_match_says_so(client: TestClient) -> None:
    assert "None of the 4 open jobs match" in client.get("/?score=90").text


def test_htmx_gets_only_the_list_and_a_clean_address(client: TestClient) -> None:
    resp = client.get("/?profile=example&role=&city=Bengaluru&score=", headers=HTMX)
    assert "<html" not in resp.text
    assert titles(resp.text) == [BACKEND]
    assert resp.headers["HX-Push-Url"] == "/?profile=example&city=Bengaluru"
    assert resp.headers["Vary"] == "HX-Request"
    assert "HX-Push-Url" not in client.get("/").headers


def test_pages_keep_the_filters_and_the_rank(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs, "PAGE_SIZE", 2)
    first = client.get("/?score=60").text
    assert titles(first) == [SRE, BACKEND]
    assert 'href="/?profile=example&amp;score=60&amp;page=2"' in first
    second = client.get("/?score=60&page=2").text
    assert titles(second) == [QA]
    assert 'start="3"' in second
    assert titles(client.get("/?score=60&page=99").text) == [QA]
    assert titles(client.get("/?score=60&page=abc").text) == [SRE, BACKEND]


def test_text_and_links_from_job_boards_are_not_trusted(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        s.execute(
            update(Posting)
            .where(Posting.title == SRE)
            .values(company_name="<script>x()</script>", apply_url="javascript:x()")
        )
        s.commit()
    resp = client.get("/")
    assert "<script>x()" not in resp.text
    assert "&lt;script&gt;x()" in resp.text
    assert "javascript:" not in resp.text
    assert "default-src 'self'" in resp.headers["Content-Security-Policy"]


def test_unknown_profile(client: TestClient) -> None:
    resp = client.get("/?profile=nobody")
    assert resp.status_code == 404
    assert "No such profile" in resp.text


def test_no_profiles_yet(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        s.execute(delete(Profile))
        s.commit()
    resp = client.get("/")
    assert resp.status_code == 200
    assert "make profiles" in resp.text


@pytest.mark.parametrize(
    ("title", "role", "expected"),
    [
        ("Senior SRE, Platform", "DevOps/SRE", True),
        ("Systems Engineer", "DevOps/SRE", False),  # related, not the role itself
        ("DevOps Sales Specialist", "DevOps/SRE", False),
        ("Data Platform Wizard", "Data Platform Wizard", True),  # no family: as written
    ],
)
def test_is_role(title: str, role: str, expected: bool) -> None:
    assert is_role(title, role) is expected


def test_related_jobs_come_after_the_role_itself(db: Engine, client: TestClient) -> None:
    network, sre = "Network Engineer", "DevOps Engineer"
    store_postings(db, [posting(network, 0), posting(sre, 0)])
    score_stale(db, now=NOW)
    with Session(db) as s:
        ids = {p.title: p.id for p in s.scalars(select(Posting))}
        for title, total in {network: 95, sre: 20}.items():  # the best score is a related job
            wanted = Prescore.posting_id == ids[title]
            s.execute(update(Prescore).where(wanted).values(total=total))
        s.commit()
    related = 'title="Close to the role you chose">Related</li>'
    for sort in ("", "&sort=newest", "&sort=company"):
        html = client.get("/?role=DevOps/SRE" + sort).text
        assert titles(html)[-1] == network and set(titles(html)[:-1]) == {SRE, sre}
        assert html.count(related) == 1 and related in html.split("<article")[-1]
        assert "<b>3</b> of 6" in html and "2 for this role, then 1 related" in html
    assert related not in client.get("/").text
    # the mark stays when a button changes the row
    headers = HTMX | {"Origin": "http://127.0.0.1"}
    for title, marked in ((network, True), (sre, False)):
        address = f"/jobs/{ids[title]}/save?view=row&role=DevOps/SRE"
        assert (related in client.post(address, headers=headers).text) is marked


def test_the_list_explains_each_score_like_the_card(db: Engine, client: TestClient) -> None:
    agent_score(db, SRE, 88.5)
    html = client.get("/").text
    popovers = re.findall(r'<div class="popover" id="why-(\d+)">(.*?)</div>', html, re.S)
    assert len(popovers) == len(re.findall('class="badge"', html)) == 4
    for posting_id, popover in popovers:
        rows = re.findall(r"<span>([^<]+)</span> <span>([\d.]+ of \d+)</span>", popover)
        assert [label for label, _ in rows] == [
            "Role fit", "Skills", "Experience", "Location", "Freshness"
        ]  # fmt: skip
        card = client.get(f"/jobs/{posting_id}").text
        assert [points for _, points in rows] == re.findall(r'class="points">([^<]+)', card)
        bars = r'<rect width="(\d+)"'
        assert re.findall(bars, popover) == re.findall(bars, card)
    assert "Why 88.5?" in popovers[0][1]
    assert "27.0 of 30" in popovers[0][1]  # the agent's, not the pre-score's


def test_small_texts() -> None:
    assert [days_ago(NOW - timedelta(days=d), NOW) for d in (-1, 0, 1, 9)] == [
        "today", "today", "1 day ago", "9 days ago"
    ]  # fmt: skip
    assert [years(*r) for r in ((None, None), (3, None), (None, 2), (2, 2), (1.5, 4))] == [
        "", "3+ yrs", "up to 2 yrs", "2 yrs", "1.5-4 yrs"
    ]  # fmt: skip
    assert web_link("https://[bad") is None
    assert web_link("//example.com/job") is None


@pytest.mark.parametrize(
    ("score", "tier"),
    [(100, "high"), (88, "high"), (87.96, "high"), (87.9, "mid"), (70, "mid"), (69.9, "low")],
)
def test_score_tiers_follow_the_number_shown(score: float, tier: str) -> None:
    assert score_tier(score) == tier


def test_small_choices_of_a_row() -> None:
    assert [score_text(n) for n in (100, 87.96, 65.5, 0)] == ["100", "88", "65.5", "0"]
    assert company_tone("Example Corp") == company_tone(" example corp ")
    assert {company_tone(f"Company {n}") for n in range(200)} == set(range(COMPANY_TONES))


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        ((None, None), None),
        ((3, 6), "fits"),
        ((4, 9), "fits"),
        ((2, None), "fits"),
        ((None, 5), "fits"),
        ((6, 9), "more"),
        ((7, None), "much more"),
        ((0, 2), "less"),
    ],
)
def test_experience_is_compared_with_the_profile(
    asked: tuple[float | None, float | None], expected: str | None
) -> None:
    assert experience_match(*asked, 3, 4) == expected
    assert experience_match(*asked, None, None) is None


def test_the_badge_says_the_years_and_whether_they_fit(db: Engine, client: TestClient) -> None:
    def badge(low: float, high: float | None) -> str:
        with Session(db) as s:
            s.execute(update(Posting).values(experience_min=low, experience_max=high))
            s.commit()
        found = re.search(r'<span class="years ([^"]+)">.*?</svg>([^<]+)</span>', html(), re.S)
        assert found is not None
        return f"{found[1]}: {found[2]}"

    def html() -> str:
        return client.get("/?role=DevOps/SRE").text

    with Session(db) as s:
        own = s.execute(select(Profile.experience_min, Profile.experience_max)).first()
    assert own is not None and own[1] is not None
    top = own[1]
    assert badge(top, None).endswith("+ yrs · fits you")
    assert badge(top + 1, top + 3).startswith("more: ")
    assert badge(top + 5, None).endswith("asks for more")


def test_apply_opens_the_company_site(db: Engine, client: TestClient) -> None:
    row = client.get("/?role=DevOps/SRE").text.split("<article")[1]
    assert re.search(r'<a class="apply" href="https://[^"]+" target="_blank"', row)
    with Session(db) as s:
        s.execute(update(Posting).values(apply_url="javascript:alert(1)"))
        s.commit()
    assert 'class="apply"' not in client.get("/").text


def test_a_filtered_count_also_says_how_many_there_are(client: TestClient) -> None:
    assert "<b>3</b> of 4 open jobs" in client.get("/?score=60").text


def picks(html: str) -> list[str]:
    part = html[html.index('id="picks"') :]
    return re.findall(r"<h3><a [^>]*>([^<]+)</a></h3>", part[: part.index("</section>")])


def test_top_picks_are_the_best_new_jobs_still_to_be_looked_at(
    db: Engine, client: TestClient
) -> None:
    names = ("Best", "Second", "Third", "Fourth", "Weak", "Old")
    store_postings(db, [posting(n, 5 if n == "Old" else 1) for n in names])
    score_stale(db, now=NOW)
    totals = dict(zip(names, (99, 98, 97, 96, 69, 100), strict=True))
    with Session(db) as s:
        for title, total in totals.items():
            found = select(Posting.id).where(Posting.title == title)
            s.execute(update(Prescore).where(Prescore.posting_id.in_(found)).values(total=total))
        best = s.scalars(select(Posting.id).where(Posting.title == "Best")).one()
        s.commit()
    html = client.get("/").text
    assert picks(html) == ["Best", "Second", "Third"]
    assert f'id="pick-{best}"' in html and f'id="job-{best}"' in html  # the list has them too
    # With a filter, a search or a later page the person is after something else; not by order.
    for address in ("/?score=50", "/?skills=Terraform", "/?show=saved"):
        assert picks(client.get(address).text) == []
    assert picks(client.get("/?sort=newest").text) == ["Best", "Second", "Third"]
    # What has been decided makes place for the next one, in the answer to the click.
    row = client.post(
        f"/jobs/{best}/save?view=row", headers=HTMX | {"Origin": "http://127.0.0.1"}
    ).text
    assert 'id="picks" aria-label="Top picks" hx-swap-oob="true"' in row
    assert picks(row) == ["Second", "Third", "Fourth"]


def test_no_good_new_jobs_no_picks(db: Engine, client: TestClient) -> None:
    with Session(db) as s:
        s.execute(update(Prescore).values(total=PICK_SCORE - 1))
        s.commit()
    html = client.get("/").text
    assert picks(html) == [] and "Top picks <span>" not in html


def test_the_greeting_follows_the_clock_of_the_person(client: TestClient) -> None:
    day = datetime(2026, 12, 15, tzinfo=INDIA)
    said = {h: greeting(day + timedelta(hours=h)) for h in (3, 4, 11, 12, 16, 17, 23)}
    assert said == {
        3: "Good evening", 4: "Good morning", 11: "Good morning", 12: "Good afternoon",
        16: "Good afternoon", 17: "Good evening", 23: "Good evening",
    }  # fmt: skip
    assert "<h1>Good afternoon, Asha</h1>" in client.get("/").text  # 09:00 UTC is 14:30


def test_a_filter_also_updates_the_tiles_above_it(client: TestClient) -> None:
    assert client.get("/").text.count('id="stats"') == 1
    part = client.get("/?days=1", headers=HTMX).text
    assert part.count('id="stats" aria-label="Quick filters" hx-swap-oob="true"') == 1
    assert part.count('aria-current="true"') == 1
    assert not re.search(r'<li id="job-\d+" hx-swap-oob', part)


def test_clear_all_keeps_the_order_only(client: TestClient) -> None:
    html = client.get("/?days=30&score=50&sort=newest&skills=Python").text
    clear = re.search(r'class="clear" href="([^"]+)"', html)
    assert clear is not None and clear[1] == "/?profile=example&amp;sort=newest"
    assert 'class="clear"' not in client.get("/").text


def test_new_jobs_stand_out_by_their_posting_time(client: TestClient) -> None:
    ages = [freshness(NOW - timedelta(days=d), NOW) for d in (-1, 0, 1, 3, 4, 40)]
    assert ages == ["today", "today", "recent", "recent", "older", "older"]
    found = re.findall(
        r'<time class="posted (\w+)".*?Posted </span>([^<]+)</time>', client.get("/?days=30").text
    )
    assert found[:3] == [("today", "Today"), ("older", "5 days ago"), ("older", "10 days ago")]


def test_facts_that_are_not_known_are_left_out(db: Engine, client: TestClient) -> None:
    places = [f"City {n}, India" for n in range(1, 6)]
    with Session(db) as s:
        s.execute(
            update(Posting)
            .where(Posting.title == SRE)
            .values(work_mode="unknown", locations=places, experience_min=None, experience_max=None)
        )
        s.commit()
    html = client.get("/?role=DevOps/SRE").text
    facts = re.search(r'<ul class="facts">(.*?)</ul>', html, re.S)
    assert facts is not None
    texts = re.sub(r"<[^>]+>", "\n", facts[1]).split("\n")
    company, *rest = [t.strip() for t in texts if t.strip()]
    assert company and rest == [*places[:3], "+2 more", "Found on:", "Greenhouse"]
    assert '<span class="years unknown">' in html and "Experience not stated</span>" in html
    assert 'title="City 4, India; City 5, India"' in html
    assert "not stated" not in client.get(card_path(db, SRE)).text.lower()


# --- the job card (JOB-46) --------------------------------------------------------------


def card_path(engine: Engine, title: str) -> str:
    with Session(engine) as s:
        return f"/jobs/{s.scalars(select(Posting.id).where(Posting.title == title)).one()}"


def test_the_card_explains_an_agent_score(db: Engine, client: TestClient) -> None:
    agent_score(db, SRE, 65.5)
    html = client.get(card_path(db, SRE)).text
    assert "<strong>65.5</strong>" in html
    assert re.findall(r'class="by[^>]*>([^<]+)', html) == ["Agent"]
    assert "Scored by test-model 2 days ago. The pre-score was 80.0." in html
    assert "Close to &lt;b&gt;the&lt;/b&gt; target." in html  # written by a model: escaped
    assert re.findall(r'class="name">([^<]+)', html) == [
        "Role fit", "Skills", "Experience", "Location", "Freshness"
    ]  # fmt: skip
    assert "27.0 of 30" in html
    assert 'aria-label="90 of 100"' in html
    assert "note on role_fit" in html
    assert re.findall(r"<li>(Python|Terraform)</li>", html) == ["Python", "Terraform"]


def test_the_card_falls_back_to_the_pre_score(db: Engine, client: TestClient) -> None:
    html = client.get(card_path(db, SRE)).text
    assert "<strong>80.0</strong>" in html
    assert re.findall(r'class="by[^>]*>([^<]+)', html) == ["Pre-score"]
    assert "No agent has read the description yet" in html
    assert "<h2>Why</h2>" not in html
    assert "posted 0 days ago" in html or "posted today" in html  # the rule's own reason
    assert len(re.findall('class="bar"', html)) == 5


def test_the_card_links_every_listing_once(db: Engine, client: TestClient) -> None:
    path = card_path(db, SRE)
    with Session(db) as s:
        for n, url in enumerate(("https://x.example.com/a", "https://x.example.com/a", "data:x")):
            s.add(
                PostingSource(
                    posting_id=int(path.rsplit("/", 1)[1]),
                    source="lever",
                    external_id=f"extra-{n}",
                    url=url,
                    last_seen_at=NOW,
                )
            )
        s.commit()
    html = client.get(path).text
    assert html.count('href="https://x.example.com/a"') == 1
    assert "data:x" not in html


def test_the_list_links_to_the_card_and_back_keeps_the_filters(
    db: Engine, client: TestClient
) -> None:
    path = card_path(db, SRE)
    query = "?profile=example&amp;city=Hyderabad&amp;score=60"
    assert f'<a href="{path}{query}">{SRE}</a>' in client.get("/?city=Hyderabad&score=60").text
    html = client.get(path + query.replace("&amp;", "&") + "&page=2&evil=1").text
    assert f'<a href="/{query}&amp;page=2">Back to the list</a>' in html


def test_an_old_posting_still_has_a_card_and_a_closed_one_has_not(
    db: Engine, client: TestClient
) -> None:
    def change(**values: object) -> None:
        with Session(db) as s:
            s.execute(update(Posting).where(Posting.title == SRE).values(**values))
            s.commit()

    path = card_path(db, SRE)
    change(posted_at=NOW - timedelta(days=400))
    assert client.get(path).status_code == 200
    change(status="closed")
    resp = client.get(path)
    assert resp.status_code == 404
    assert "This job is closed" in resp.text
    assert "put it back" not in resp.text  # a board lists it, so the board decides


@pytest.mark.parametrize("key", ["0", "999999999", "abc", "-1", "9" * 30])
def test_no_such_job(client: TestClient, key: str) -> None:
    resp = client.get(f"/jobs/{key}")
    assert resp.status_code == 404
    assert "No such job" in resp.text


def test_the_card_needs_a_known_profile(db: Engine, client: TestClient) -> None:
    assert client.get(card_path(db, SRE) + "?profile=nobody").status_code == 404
