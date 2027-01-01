"""Common posting schema: every adapter converts, descriptions are cleaned, tables hold it."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, PostingSource, Run
from jobops.postings import NormalizedPosting, clean_html, from_source, html_to_text
from jobops.sources import (
    ADAPTERS,
    AdzunaAdapter,
    AshbyAdapter,
    CompanyTarget,
    EightfoldAdapter,
    GreenhouseAdapter,
    HimalayasAdapter,
    KekaAdapter,
    LeverAdapter,
    OracleAdapter,
    SitemapAdapter,
    WeWorkRemotelyAdapter,
    WorkableAdapter,
)
from jobops.sources.base import SourceAdapter, SourcePosting
from jobops.sources.remote_boards import feed_items
from jobops.sources.sitemap import job_page

FIXTURES = Path(__file__).parent / "fixtures"
COMPANY = CompanyTarget(name="Example Corp", board_slug="examplecorp", company_id=7)
SAMPLES: dict[str, tuple[type[SourceAdapter], str]] = {
    "greenhouse": (GreenhouseAdapter, "greenhouse/jobs.json"),
    "lever": (LeverAdapter, "lever/postings.json"),
    "ashby": (AshbyAdapter, "ashby/job-board.json"),
    "keka": (KekaAdapter, "keka/jobs.json"),
    "workable": (WorkableAdapter, "workable/widget.json"),
    "eightfold": (EightfoldAdapter, "eightfold/jobs.json"),
    "oracle": (OracleAdapter, "oracle/jobs.json"),
    "sitemap": (SitemapAdapter, "sitemap/job.html"),
    "adzuna": (AdzunaAdapter, "adzuna/search.json"),
    "himalayas": (HimalayasAdapter, "himalayas/search.json"),
    "weworkremotely": (WeWorkRemotelyAdapter, "weworkremotely/feed.rss"),
}


def sample_postings(source: str) -> list[SourcePosting]:
    adapter_cls, path = SAMPLES[source]
    text = (FIXTURES / path).read_text(encoding="utf-8")
    if source == "sitemap":  # a page, with the address it was found at
        page = job_page("https://jobs.example.com/job/1000001/DevOps-Engineer")
        return SitemapAdapter().parse(COMPANY, {"page": page, "html": text})
    if source == "weworkremotely":
        # Only its jobs open to a country we search have a place
        found = WeWorkRemotelyAdapter().parse(COMPANY, feed_items(text))
        return [posting for posting in found if posting.locations]
    data = json.loads(text)
    # Eightfold and Oracle have two parts in their slug
    target = replace(COMPANY, board_slug="jobs.example.com/example.com")
    company = target if source in ("eightfold", "oracle") else COMPANY
    return adapter_cls().parse(company, data)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


def test_every_registered_adapter_has_a_sample() -> None:
    classes = {source: adapter for source, (adapter, _) in SAMPLES.items()}
    assert classes == dict(ADAPTERS), "add a sample for each new adapter here"


@pytest.mark.parametrize("source", sorted(SAMPLES))
def test_every_adapter_output_converts(source: str) -> None:
    postings = sample_postings(source)
    assert postings
    for sp in postings:
        norm = from_source(sp, company_id=COMPANY.company_id)
        assert isinstance(norm, NormalizedPosting)
        assert (norm.source, norm.external_id) == (source, sp.external_id)
        assert norm.company == "Example Corp" and norm.company_id == 7
        assert norm.title == sp.title
        assert norm.apply_url == sp.url
        assert norm.locations, "every sample posting has a place"
        if norm.description_html:
            assert "<script" not in norm.description_html
            assert norm.description_text


def test_greenhouse_description_is_cleaned_to_text() -> None:
    [sre, _] = [from_source(p) for p in sample_postings("greenhouse")]
    assert sre.description_html == (
        "<p>Run <strong>Kubernetes</strong> &amp; Terraform at scale.</p>"
    )
    assert sre.description_text == "Run Kubernetes & Terraform at scale."


def test_lever_sections_become_bullets() -> None:
    devops = from_source(sample_postings("lever")[0])
    assert devops.description_text == (
        "Build and run our CI/CD platform.\n"
        "What you'll do:\n"
        "- Own Terraform modules\n"
        "- Run Kubernetes\n"
        "You have:\n"
        "- 1-3 years with Linux and Python\n"
        "Example Corp is an equal opportunity employer."
    )
    assert (devops.experience_min, devops.experience_max) == (1.0, 3.0)


# Adzuna has one place per result; the others are remote only or have American samples
@pytest.mark.parametrize("source", ["ashby", "greenhouse", "keka", "lever", "workable"])
def test_locations_and_work_mode_are_parsed(source: str) -> None:
    by_id = {p.external_id: from_source(p) for p in sample_postings(source)}
    first, remote, *_ = by_id.values()
    assert first.locations == ("Bengaluru, India", "Hyderabad, India")
    assert remote.locations == ("Remote, India",)
    assert remote.work_mode == "remote"


def test_title_experience_counts_when_description_is_silent() -> None:
    sp = SourcePosting(
        source="lever", external_id="x", title="Data Analyst (0-2 yrs)",
        company="Example Corp", url="https://example.com/x",
    )  # fmt: skip
    norm = from_source(sp)
    assert (norm.experience_min, norm.experience_max) == (0.0, 2.0)


def test_clean_html_drops_risky_parts_and_attributes() -> None:
    html = (
        '<div style="color:red" class="x"><p onclick="steal()">Hi '
        '<a href="javascript:alert(1)">bad</a> <a href="https://example.com" target="_blank">ok</a>'
        "<script>alert(1)</script></p><iframe src=x></iframe><img src=x onerror=y>"
        "<form><input></form><style>p{}</style></div>"
    )
    assert clean_html(html) == (
        '<div><p>Hi <a>bad</a> <a href="https://example.com">ok</a></p></div>'
    )


@pytest.mark.parametrize("html", [None, "", "   ", "<p> </p><script>x()</script>"])
def test_clean_html_empty_becomes_none(html: str | None) -> None:
    assert clean_html(html) is None


def test_html_to_text_keeps_lines_and_squashes_spaces() -> None:
    html = "<h3>About</h3><p>We   build\n things.</p><br><ul><li>A</li><li>B <b>bold</b></li></ul>"
    assert html_to_text(html) == "About\nWe build things.\n\n- A\n- B bold"


def test_schema_rejects_bad_values() -> None:
    base = {"source": "lever", "external_id": "1", "company": "A", "apply_url": "https://x"}
    with pytest.raises(ValidationError):
        NormalizedPosting(**base, title="")  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValidationError):
        NormalizedPosting(**base, title="SRE", work_mode="sometimes")  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValidationError):
        NormalizedPosting(**base, title="SRE", experience_min=-1)  # pyright: ignore[reportArgumentType]
    ok = NormalizedPosting(**base, title="  Senior   SRE ")  # pyright: ignore[reportArgumentType]
    assert ok.title == "Senior SRE"


# --- tables -----------------------------------------------------------------------


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.execute(delete(Company))
        s.commit()
    return engine


def test_posting_with_two_sources_round_trips(clean: Engine) -> None:
    with Session(clean) as s:
        acme = Company(name="Acme", ats="greenhouse", board_slug="acme")
        run = Run(trigger="manual")
        s.add_all([acme, run])
        s.flush()
        posting = Posting(
            fingerprint="f" * 64,
            company_id=acme.id,
            company_name="Acme",
            title="Site Reliability Engineer",
            locations=["Bengaluru, India", "Hyderabad, India"],
            work_mode="hybrid",
            experience_min=1,
            experience_max=3.5,
            skills=["kubernetes", "terraform"],
            apply_url="https://example.com/1",
            sources=[
                PostingSource(source="greenhouse", external_id="1001", url="https://gh/1001"),
                PostingSource(
                    source="adzuna", external_id="az-9", url="https://az/9", last_run_id=run.id
                ),
            ],
        )
        s.add(posting)
        s.commit()

        stored = s.scalars(select(Posting)).one()
        assert stored.status == "new"
        assert stored.locations == ["Bengaluru, India", "Hyderabad, India"]
        assert (stored.experience_min, stored.experience_max) == (1.0, 3.5)
        assert sorted(src.source for src in stored.sources) == ["adzuna", "greenhouse"]
        assert stored.first_seen_at is not None

        s.delete(stored)
        s.commit()
        assert s.scalars(select(PostingSource)).all() == []


@pytest.mark.parametrize(
    "field",
    [
        {"status": "deleted"},
        {"work_mode": "sometimes"},
        {"experience_min": 5, "experience_max": 2},
    ],
)
def test_posting_rules(clean: Engine, field: dict[str, object]) -> None:
    with Session(clean) as s:
        s.add(
            Posting(
                fingerprint="a" * 64,
                company_name="Acme",
                title="SRE",
                apply_url="https://x",
                **field,
            )
        )
        with pytest.raises(IntegrityError):
            s.commit()


def test_fingerprint_and_source_listing_are_unique(clean: Engine) -> None:
    def posting(fp: str, ext: str) -> Posting:
        return Posting(
            fingerprint=fp,
            company_name="Acme",
            title="SRE",
            apply_url="https://x",
            sources=[PostingSource(source="lever", external_id=ext, url="https://x")],
        )

    with Session(clean) as s:
        s.add(posting("b" * 64, "1"))
        s.commit()
        s.add(posting("b" * 64, "2"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()
        s.add(posting("c" * 64, "1"))
        with pytest.raises(IntegrityError):
            s.commit()
