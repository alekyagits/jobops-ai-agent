"""Skills taxonomy (JOB-37): extraction from postings and matching to the experience bank."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Posting
from jobops.postings import from_source
from jobops.postings.dedupe import store_postings
from jobops.postings.skills import (
    AREAS,
    SkillIndex,
    TaxonomyError,
    backfill,
    canonical_skill,
    default_index,
    extract_skills,
    main,
    match_skills,
    search_skills,
)
from jobops.sources.base import SourcePosting

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLES: list[dict[str, Any]] = yaml.safe_load(
    (FIXTURES / "skills" / "samples.yaml").read_text("utf-8")
)


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["text"][:40] for s in SAMPLES])
def test_samples(sample: dict[str, Any]) -> None:
    assert list(extract_skills(sample["text"])) == sample["expect"]


def test_taxonomy_covers_every_role_family() -> None:
    index = default_index()
    areas = {s.area for s in index.skills}
    assert {"software", "devops", "automation", "ai"} <= areas
    assert set(AREAS) >= areas
    assert len(index.skills) >= 100


def test_title_and_description_both_count() -> None:
    assert extract_skills("Senior SRE (Kubernetes)", "We use Terraform.", None) == (
        "Kubernetes",
        "SRE",
        "Terraform",
    )


@pytest.mark.parametrize(
    ("name", "canonical"),
    [
        ("k8s", "Kubernetes"),
        ("Google Cloud", "GCP"),
        ("golang", "Go"),
        ("Go", "Go"),
        ("postgres", "PostgreSQL"),
        ("  GitLab   CI ", "GitLab CI"),
        ("Cobol", None),
    ],
)
def test_canonical_names(name: str, canonical: str | None) -> None:
    assert canonical_skill(name) == canonical


def test_match_skills_uses_any_spelling_in_the_bank() -> None:
    m = match_skills(["Kubernetes", "Python", "Terraform", "Go"], ["k8s", "python3", "Cobol"])
    assert m.matched == ("Kubernetes", "Python")
    assert m.missing == ("Go", "Terraform")
    assert m.ratio == 0.5
    assert match_skills([], ["Python"]).ratio == 0.0
    assert match_skills(["Cobol"], ["cobol"]).matched == ("Cobol",)  # unknown, same name


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("skills: []", "invalid"),
        ("skills: [{name: X, area: marketing, category: AI}]", "invalid"),
        ("skills: [{name: X, area: ai, category: AI, extra: 1}]", "invalid"),
        (
            "skills: [{name: X, area: ai, category: AI}, "
            "{name: Y, area: ai, category: AI, aliases: [x]}]",
            "repeats",
        ),
        (
            "skills: [{name: X, area: ai, category: AI, aliases: [Y]}, "
            "{name: Y, area: ai, category: AI}]",
            "repeats",
        ),
        ("skills: [", "invalid"),
    ],
)
def test_bad_taxonomies_are_refused(text: str, error: str) -> None:
    with pytest.raises(TaxonomyError, match=error):
        SkillIndex.parse(text)


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("We run k8s", ["Kubernetes"]),
        ("We run EKS", ["Amazon EKS", "Kubernetes"]),
        ("Functions on AWS Lambda", ["AWS Lambda"]),
        ("EC2, Lambda and S3", ["Amazon EC2", "Amazon S3", "AWS Lambda"]),
        ("Pass a lambda to sort()", []),
        ("Built at Google with a go-to attitude, on the go", []),
        ("Our Go-To-Market team", []),
        ("Services in Go and Python", ["Go", "Python"]),
        ("Golang", ["Go"]),
        ("The Go language", ["Go"]),
        ("Go above and beyond", []),
        ("Python, R and SQL", ["Python", "R", "SQL"]),
        ("R&D and HR teams", []),
        ("C. Duties and benefits", []),
        ("Patient records (EHR/EMR)", []),
        ("Spark, AWS EMR", ["Amazon EMR", "AWS", "Spark"]),
        ("Firmware in C/C++", ["C", "C++"]),
        ("A Series C company with C-level access", []),
        ("Secrets in Azure Key Vault", ["Azure"]),
        ("Terraform, Vault, Consul", ["Consul", "HashiCorp Vault", "Terraform"]),
        ("A bedrock of trust; glue people together", []),
    ],
)
def test_what_a_job_can_be_searched_by(text: str, found: list[str]) -> None:
    assert list(search_skills(text)) == found


def test_search_only_skills_never_reach_a_score() -> None:
    assert extract_skills("EKS, S3, Lambda and Splunk") == ("Kubernetes",)
    assert canonical_skill("eks") == "Kubernetes"
    assert canonical_skill("Splunk") is None


def test_exact_names_are_case_sensitive() -> None:
    index = SkillIndex.parse(
        "skills: [{name: Go, area: software, category: AI, aliases: [golang], exact: [Go]}]"
    )
    assert index.extract("Python, Go.") == ("Go",)
    assert index.extract("python, go.") == ()
    assert index.extract("golang") == ("Go",)


def test_normalized_postings_carry_skills() -> None:
    posting = SourcePosting(
        source="greenhouse",
        external_id="1",
        title="DevOps Engineer",
        company="Example Corp",
        url="https://boards.example.com/1",
        locations=("Bengaluru",),
        description_html="<p>Run <b>Kubernetes</b> with Terraform and GitHub Actions.</p>",
    )
    assert from_source(posting).skills == ("GitHub Actions", "Kubernetes", "Terraform")


def test_cli_check_and_extract(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main(["check"])
    assert "skills taxonomy OK" in capsys.readouterr().out
    text = tmp_path / "jd.txt"
    text.write_text("Python and k8s", encoding="utf-8")
    main(["extract", str(text)])
    assert capsys.readouterr().out.split() == ["Kubernetes", "Python"]


def test_backfill_fills_stored_postings(engine: Engine) -> None:
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.commit()
    posting = from_source(
        SourcePosting(
            source="lever",
            external_id="2",
            title="Automation Engineer",
            company="Example Corp",
            url="https://jobs.example.com/2",
            description_html="<p>Selenium and Python.</p>",
        )
    )
    store_postings(engine, [posting.model_copy(update={"skills": ()})])
    assert backfill(engine) == 1
    assert backfill(engine) == 0
    with Session(engine) as s:
        assert s.scalars(select(Posting.skills)).one() == ["Python", "Selenium"]
