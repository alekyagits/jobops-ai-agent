"""Pre-score rules (JOB-38): each dimension on its own, and whole scores."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from jobops.resume_reading import families
from jobops.scoring.rules import (
    DIMENSIONS,
    NEUTRAL,
    Place,
    PostingFacts,
    ProfileFacts,
    RoleIndex,
    experience_fit,
    freshness_fit,
    is_role,
    location_fit,
    prescore,
    role_fit,
    role_match,
    skills_fit,
)

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
WEIGHTS = {"role_fit": 30, "skills": 30, "experience": 20, "location": 15, "freshness": 5}
ALL_MODES = frozenset({"remote", "hybrid", "onsite"})

PROFILE = ProfileFacts(
    target_roles=("Software Engineer", "DevOps/SRE", "Automation Engineer", "AI Engineer"),
    experience_min=0,
    experience_max=3,
    places=(
        Place("Hyderabad", ALL_MODES),
        Place("Bengaluru", ALL_MODES),
        Place("India", frozenset({"remote"})),
    ),
    weights=WEIGHTS,
    bank_skills=("Python", "k8s", "Terraform"),
)


def posting(**overrides: object) -> PostingFacts:
    fields: dict[str, object] = {
        "title": "DevOps Engineer",
        "skills": ("AWS", "Kubernetes", "Python", "Terraform"),
        "experience_min": 2.0,
        "experience_max": 4.0,
        "locations": ("Hyderabad, India",),
        "work_mode": "hybrid",
        "posted_at": NOW - timedelta(days=2),
    }
    fields.update(overrides)
    return PostingFacts(**fields)  # type: ignore[arg-type]


# --- whole scores ----------------------------------------------------------------------


def test_a_good_fit_scores_high_with_its_breakdown() -> None:
    b = prescore(posting(), PROFILE, NOW)
    assert b.points == {
        "role_fit": 30.0,
        "skills": 22.5,
        "experience": 20.0,
        "location": 15.0,
        "freshness": 5.0,
    }
    assert b.total == 92.5
    assert b.matched_skills == ("Kubernetes", "Python", "Terraform")
    assert b.missing_skills == ("AWS",)
    assert set(b.notes) == set(DIMENSIONS)
    assert b.notes["role_fit"] == "matches DevOps/SRE"


def test_a_senior_mismatch_scores_low_but_is_still_scored() -> None:
    b = prescore(
        posting(
            title="Principal Site Reliability Engineer", experience_min=12.0, experience_max=None
        ),
        PROFILE,
        NOW,
    )
    assert b.points["role_fit"] == 9.0  # strong match x0.3 for a 0-3 yr band
    assert b.points["experience"] == 0.0
    assert 0 < b.total < 60
    assert "principal" in b.notes["role_fit"]


def test_scores_are_deterministic_and_within_bounds() -> None:
    p = posting()
    assert prescore(p, PROFILE, NOW) == prescore(p, PROFILE, NOW)
    worst = prescore(
        posting(
            title="Account Executive",
            skills=("Salesforce",),
            experience_min=15.0,
            experience_max=None,
            locations=("Remote, United States",),
            posted_at=NOW - timedelta(days=90),
        ),
        PROFILE,
        NOW,
    )
    assert worst.total == 0.0


def test_weights_decide_the_points() -> None:
    weights = {"role_fit": 0, "skills": 100, "experience": 0, "location": 0, "freshness": 0}
    profile = replace(PROFILE, weights=weights)
    b = prescore(posting(), profile, NOW)
    assert b.total == 75.0  # 3 of 4 skills
    assert b.points["role_fit"] == 0.0


def test_missing_information_is_neutral() -> None:
    b = prescore(
        posting(skills=(), experience_min=None, experience_max=None, locations=(), posted_at=None),
        PROFILE,
        NOW,
    )
    for dim in ("skills", "experience", "location", "freshness"):
        assert b.fractions[dim] == NEUTRAL


# --- role fit --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "fraction"),
    [
        ("Software Engineer II", 1.0),
        ("Backend Developer (Python)", 1.0),
        ("Member of Technical Staff", 1.0),  # not "Staff" level
        ("Site Reliability Engineer", 1.0),
        ("Platform Engineer - Kubernetes", 1.0),
        ("SDET", 1.0),
        ("QA Automation Engineer", 1.0),
        ("Machine Learning Engineer", 1.0),
        ("AI/ML Engineer", 1.0),
        ("GenAI Developer", 1.0),
        ("Data Scientist", 0.6),
        ("Security Engineer", 0.6),
        ("Manual QA Tester", 0.6),
        ("Hardware Design Engineer", 0.25),
        ("Senior Software Engineer", 0.75),
        ("Staff Software Engineer", 0.3),
        ("Engineering Manager, DevOps", 0.5),
        ("Staff Engineer, Hardware", 0.075),
        ("Director of Engineering", 0.025),
        ("Sales Engineer", 0.0),
        ("Technical Recruiter", 0.0),
        ("Product Manager, AI", 0.0),
        ("Office Coordinator", 0.0),
    ],
)
def test_role_fit(title: str, fraction: float) -> None:
    assert role_fit(title, PROFILE)[0] == pytest.approx(fraction)


def test_seniority_only_counts_against_a_junior_band() -> None:
    senior = replace(PROFILE, experience_min=6, experience_max=10)
    assert role_fit("Senior Software Engineer", senior)[0] == 1.0
    assert role_fit("Software Engineer Intern", senior)[0] == 0.5
    assert role_fit("Software Engineer Intern", PROFILE)[0] == 1.0


def test_unknown_target_roles_match_as_written() -> None:
    profile = replace(PROFILE, target_roles=("Data Engineer",))
    assert role_fit("Senior Data Engineer", profile)[0] == 0.75
    assert role_fit("Frontend Engineer", profile)[0] == 0.25


@pytest.mark.parametrize(
    ("title", "fraction", "listed"),
    [
        ("DBA", 1.0, True),
        ("Oracle Apps DBA - L2", 1.0, True),
        ("Associate Database Engineer", 1.0, True),
        ("Database Reliability Engineer", 1.0, True),
        ("PL/SQL Developer", 1.0, True),
        ("Lead Database Administrator", 0.5, True),  # listed, but above the band
        ("Software Engineer - Databases", 1.0, True),
        ("Software Development Engineer in Test, Database Automation", 1.0, True),
        ("Software Engineer", 0.25, False),
        ("Database Sales Manager", 0.0, False),
    ],
)
def test_dba_titles(title: str, fraction: float, listed: bool) -> None:
    dba = replace(PROFILE, target_roles=("DBA",))
    assert role_fit(title, dba)[0] == pytest.approx(fraction)
    assert is_role(title, "DBA") is listed


@pytest.mark.parametrize(
    ("role", "title", "match"),
    [
        ("AI Engineer", "Junior AIML Engineer", "exact"),
        ("AI Engineer", "AI Development Engineer", "exact"),
        ("AI Engineer", "Software Engineer II, AI Platform", "exact"),  # the level is left out
        ("AI Engineer", "SDET - AI Engineering", "related"),
        ("AI Engineer", "Data Scientist", "related"),
        ("AI Engineer", "Learning Architect, AI Readiness", None),  # "AI" alone is not enough
        ("AI Engineer", "Analog Design Engineer, AI for Chip Design", None),
        ("Software Engineer", "Principal Engineer (MERN Stack)", "exact"),
        ("Software Engineer", "Senior Engineer - Software (Python)", "exact"),
        ("Software Engineer", "Manager, Software Engineering", "related"),
        ("DevOps/SRE", "Security Engineer", "related"),
        ("DevOps/SRE", "Hardware Systems Engineer, Thermal", None),
        ("Automation Engineer", "Senior Quality Assurance Engineer - Zuora", "exact"),
        ("Automation Engineer", "Compliance Testing & Monitoring Specialist", None),
        ("DBA", "Software Engineer - Postgres", "related"),
        ("Platform Engineer", "Site Reliability Engineer", "related"),
        ("Release Engineer", "Software Engineer, CI/CD", "exact"),
        ("MLOPS", "ML Infrastructure Engineer", "exact"),
        ("MLOPS", "Machine Learning Engineer", "related"),
        ("AIOPS", "Senior AI Operations Engineer", "exact"),
        ("AIOPS", "Analyst, Audit AI OPS", None),
        ("DevSecOps Engineer", "Cloud Security Engineer", "exact"),
        ("DevSecOps Engineer", "Security Engineer", "related"),
        ("Data Engineer", "Data Engineer III", "exact"),  # no family: as written
        ("Data Engineer II", "Senior Data Engineer", "exact"),
        ("AI Engineer", "AI Sales Engineer", None),
    ],
)
def test_role_match(role: str, title: str, match: str | None) -> None:
    assert role_match(title, role) == match


def test_narrow_roles_are_not_offered_to_a_new_person() -> None:
    offered = ["Software Engineer", "DevOps/SRE", "Automation Engineer", "AI Engineer", "DBA"]
    assert families() == offered


def test_role_families_file_is_validated() -> None:
    with pytest.raises(ValueError, match="strong"):
        RoleIndex.parse("families: [{name: X, names: [x], strong: []}]")


# --- skills, experience, location, freshness ----------------------------------------


def test_skills_cap_long_wish_lists() -> None:
    wanted = ("Python", "Kubernetes", "Terraform", "Go", "Rust", "Kafka", "Redis", "Spark")
    fraction, matched, missing, why = skills_fit(wanted, ["python", "k8s", "terraform"])
    assert fraction == 0.5  # 3 matched out of at most 6 counted
    assert matched == ("Kubernetes", "Python", "Terraform")
    assert len(missing) == 5
    assert why == "3 of 8 skills"
    assert skills_fit(("Python",), ["Python"])[0] == 1.0
    assert skills_fit((), ["Python"])[0] == NEUTRAL


@pytest.mark.parametrize(
    ("lo", "hi", "fraction"),
    [
        (0.0, 2.0, 1.0),
        (2.0, 5.0, 1.0),  # overlaps 0-3
        (3.0, None, 1.0),  # "3+"
        (5.0, None, 0.5),  # two years above
        (7.0, 10.0, 0.0),
        (None, 1.0, 1.0),
        (None, None, NEUTRAL),
    ],
)
def test_experience_fit(lo: float | None, hi: float | None, fraction: float) -> None:
    assert experience_fit(lo, hi, PROFILE)[0] == pytest.approx(fraction)


def test_experience_below_the_band_costs_less() -> None:
    senior = replace(PROFILE, experience_min=5, experience_max=8)
    assert experience_fit(0.0, 2.0, senior)[0] == pytest.approx(0.55)


@pytest.mark.parametrize(
    ("locations", "mode", "fraction"),
    [
        (("Hyderabad, India",), "onsite", 1.0),
        (("Bengaluru, India",), "unknown", 0.7),
        (("Remote, India",), "remote", 1.0),
        (("Pune, India", "Hyderabad, India"), "hybrid", 1.0),  # best place counts
        (("Pune, India",), "onsite", 0.2),
        (("Pune, India",), "remote", 1.0),  # remote from India
        (("Remote, Anywhere",), "remote", 0.8),
        (("Remote, United States",), "remote", 0.0),
        (("Berlin, Germany",), "onsite", 0.0),
        ((), "unknown", NEUTRAL),
    ],
)
def test_location_fit(locations: tuple[str, ...], mode: str, fraction: float) -> None:
    assert location_fit(locations, mode, PROFILE)[0] == pytest.approx(fraction)


def test_location_respects_wanted_work_modes() -> None:
    onsite_only = replace(PROFILE, places=(Place("Hyderabad", frozenset({"onsite"})),))
    assert location_fit(("Hyderabad, India",), "hybrid", onsite_only)[0] == 0.3
    assert location_fit(("Remote, India",), "remote", onsite_only)[0] == 0.3


@pytest.mark.parametrize(
    ("days", "fraction"), [(0, 1.0), (3, 1.0), (16.5, 0.5), (30, 0.0), (60, 0.0)]
)
def test_freshness_fit(days: float, fraction: float) -> None:
    assert freshness_fit(NOW - timedelta(days=days), NOW)[0] == pytest.approx(fraction)
