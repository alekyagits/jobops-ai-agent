"""Scores follow the countries a profile names (JOB-109)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import AgentScore, Posting, Prescore, Profile
from jobops.llm import Author, make_backend
from jobops.onboarding import choices
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.postings.location import canonical_place, place_labels
from jobops.profiles import ProfileError, load_profile, sync_profiles
from jobops.scoring.agent import ScoreJob
from jobops.scoring.prescore import score_stale
from jobops.scoring.ranking import JobFilter, ranked_jobs
from jobops.scoring.rules import NEUTRAL, ProfileFacts, location_fit, profile_facts
from jobops.settings import get_settings

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
ALL_MODES = ["remote", "hybrid", "onsite"]
GOOD: dict[str, Any] = {
    **{
        d: {"rating": 80, "note": "Fits."} for d in ("role_fit", "skills", "experience", "location")
    },
    "why": "Fits well.",
    "matched_skills": [],
    "missing_skills": [],
}


@pytest.fixture
def regions(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    def switch(*names: str, places: str = "") -> None:
        monkeypatch.setenv("JOBOPS_REGIONS", "[" + ", ".join(f'"{n}"' for n in names) + "]")
        monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", places)
        get_settings.cache_clear()

    yield switch
    get_settings.cache_clear()


@pytest.fixture
def clean(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    yield engine
    wipe()


def person(*places: tuple[str, list[str]]) -> ProfileFacts:
    found = [{"city": canonical_place(city), "work_modes": modes} for city, modes in places]
    return profile_facts(["SRE"], 0, 3, found, {}, [])


def write(tmp: Path, *cities: str) -> Path:
    data: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["profile"]["id"] = "asha"
    data["profile"]["locations"] = [{"city": c, "work_modes": ALL_MODES} for c in cities]
    path = tmp / "asha.yaml"
    path.write_text(json.dumps(data, default=str), encoding="utf-8")  # JSON is YAML too
    return path


def store(engine: Engine, *places: str) -> None:
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id=place,
                company="Example Corp",
                title=f"Site Reliability Engineer {n}",
                locations=(place,),
                work_mode="hybrid",
                apply_url=f"https://boards.example.com/{n}",
                posted_at=NOW - timedelta(days=1),
            )
            for n, place in enumerate(places)
        ],
    )


def location_points(engine: Engine) -> dict[str, float]:
    with Session(engine) as s:
        rows = s.execute(select(Posting.locations, Prescore.location).join(Prescore)).all()
    return {places[0]: points for places, points in rows}


# --- the rule ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("indian", "american", "mode"),
    [
        ("Bengaluru, India", "Austin, TX, United States", "onsite"),
        ("Bengaluru, India", "Austin, TX, United States", "unknown"),
        ("Pune, India", "Boston, MA, United States", "onsite"),
        ("Remote, India", "Remote, United States", "remote"),
        ("India", "United States", "unknown"),
        ("Remote, Anywhere", "Remote, Anywhere", "remote"),
        ("Berlin, Germany", "Berlin, Germany", "onsite"),
        ("Remote, Canada", "Remote, Canada", "remote"),
    ],
)
def test_the_us_counts_like_india(indian: str, american: str, mode: str) -> None:
    in_india = person(("Bengaluru", ALL_MODES), ("India", ["remote"]))
    in_us = person(("Austin", ALL_MODES), ("United States", ["remote"]))
    want = location_fit((indian,), mode, in_india)[0]
    assert location_fit((american,), mode, in_us)[0] == want


@pytest.mark.parametrize("mode", ["onsite", "hybrid", "remote", "unknown"])
def test_another_country_scores_nothing(mode: str) -> None:
    in_india = person(("Bengaluru", ALL_MODES), ("India", ["remote"]))
    in_us = person(("Austin, TX", ALL_MODES), ("United States", ["remote"]))
    assert location_fit(("Austin, TX, United States",), mode, in_india) == (0.0, "outside India")
    assert location_fit(("Bengaluru, India",), mode, in_us) == (0.0, "outside United States")
    assert location_fit(("Remote, India",), mode, person(("Austin", ["onsite"])))[0] == 0


def test_remote_is_asked_for_each_country() -> None:
    both = person(("Bengaluru", ["onsite"]), ("United States", ["remote"]))
    assert location_fit(("Remote, United States",), "remote", both)[0] == 1.0
    assert location_fit(("Remote, India",), "remote", both)[0] == 0.3
    assert location_fit(("Remote, APAC",), "remote", both)[0] == 0.3
    assert location_fit(("Remote, Anywhere",), "remote", both)[0] == 0.8
    assert location_fit(("Oslo",), "onsite", both) == (0.0, "outside India and United States")
    assert location_fit(("Remote, APAC",), "remote", person(("Austin", ALL_MODES)))[0] == 0


def test_us_states() -> None:
    texan = person(("Texas", ["onsite", "remote"]))
    assert location_fit(("Austin, TX, United States",), "onsite", texan)[0] == 1.0
    assert location_fit(("Texas, United States",), "onsite", texan)[0] == 1.0
    assert location_fit(("Boston, MA, United States",), "onsite", texan)[0] == 0.2
    assert location_fit(("Remote, TX, United States",), "remote", texan)[0] == 1.0
    in_austin = person(("Austin", ALL_MODES))
    assert location_fit(("Remote, TX, United States",), "remote", in_austin)[0] == 1.0
    fraction, why = location_fit(("Remote, CA, United States",), "remote", texan)
    assert (fraction, why) == (
        NEUTRAL,
        "Remote, CA, United States: remote, perhaps only from CA",
    )


def test_places_are_spelled_as_in_postings() -> None:
    given = ["Bangalore", "India", "austin, texas", "Seattle", "USA", "Texas", "Somewhere"]
    assert [canonical_place(p) for p in given] == [
        "Bengaluru", "India", "Austin, TX", "Seattle, WA", "United States", "Texas", "Somewhere",
    ]  # fmt: skip
    assert place_labels("Bengaluru") == ("Bengaluru, India",)
    assert place_labels("Austin, TX") == ("Austin, TX, United States",)
    assert place_labels("United States") == ("Remote, United States", "United States")


# --- the switch -------------------------------------------------------------------------


def test_a_profile_cannot_name_a_place_that_is_off(
    tmp_path: Path, regions: Callable[..., None]
) -> None:
    path = write(tmp_path, "Hyderabad", "Austin, TX")
    regions("india")
    with pytest.raises(ProfileError) as caught:
        load_profile(path)
    [problem] = caught.value.problems
    assert "locations.1: Austin, TX" in problem and "JOBOPS_REGIONS" in problem
    regions("india", "us")
    assert load_profile(path).profile.locations[1].city == "Austin, TX"


def test_scores_follow_the_switch(
    clean: Engine, tmp_path: Path, regions: Callable[..., None]
) -> None:
    regions("india", "us")
    sync_profiles(clean, [write(tmp_path, "Hyderabad", "Austin")])
    indian, american = "Hyderabad, India", "Austin, TX, United States"
    store(clean, indian, american)
    score_stale(clean, now=NOW)
    both = location_points(clean)
    assert both[indian] == both[american] > 0

    regions("india")  # nothing else changed, and still the scores are renewed
    score_stale(clean, now=NOW)
    assert location_points(clean) == {indian: both[indian], american: 0}
    regions("india", "us")
    score_stale(clean, now=NOW)
    assert location_points(clean) == both


def test_the_agent_sees_the_country_and_old_scores_still_hold(
    clean: Engine, tmp_path: Path, regions: Callable[..., None]
) -> None:
    regions("india", "us")
    sync_profiles(clean, [write(tmp_path, "Hyderabad", "Austin")])
    store(clean, "Hyderabad, India")
    score_stale(clean, now=NOW)
    backend = make_backend([ScoreJob(clean, "asha", clock=lambda: NOW)])
    [key] = backend.pending("score", 5)
    places = backend.task("score", key).context["profile"]["locations"]
    assert [p["country"] for p in places] == ["India", "United States"]

    backend.accept("score", key, GOOD, Author(agent="test", model="test"))
    assert backend.pending("score", 5) == []
    regions("india")  # the person's places are others now, so the job is judged again
    assert backend.pending("score", 5) == [key]
    with Session(clean) as s:
        assert s.scalars(select(AgentScore)).one().total > 0


def test_the_city_filter_finds_us_jobs(
    clean: Engine, tmp_path: Path, regions: Callable[..., None]
) -> None:
    regions("india", "us")
    sync_profiles(clean, [write(tmp_path, "Austin", "United States")])
    store(clean, "Austin, TX, United States", "Remote, United States", "Hyderabad, India")
    score_stale(clean, now=NOW)
    with Session(clean) as s:
        profile = s.scalars(select(Profile.id)).one()

    def found(city: str) -> list[str]:
        page = ranked_jobs(clean, profile, JobFilter(city=city), NOW, 1, 10)
        return [job.locations[0] for job in page.jobs]

    assert found("Austin, TX") == ["Austin, TX, United States"]
    assert found("United States") == ["Remote, United States"]


def test_a_city_without_its_country_can_be_picked(regions: Callable[..., None]) -> None:
    regions("us", places='["Remote, United States", "Austin, TX"]')
    assert choices()[0].places == ("Austin, TX",)


def test_anywhere_in_the_country_is_every_place_in_it() -> None:
    anywhere = person(("United States", ALL_MODES))
    for mode in ("remote", "hybrid", "onsite"):
        assert location_fit(("Austin, TX, United States",), mode, anywhere)[0] == 1.0
    assert location_fit(("Austin, TX, United States",), "unknown", anywhere)[0] == 0.7
    assert location_fit(("Bengaluru, India",), "onsite", anywhere)[0] == 0.0
    # Only remote work anywhere does not make every city a wanted one
    remote_only = person(("Austin, TX", ["onsite"]), ("United States", ["remote"]))
    assert location_fit(("Boston, MA, United States",), "onsite", remote_only)[0] == 0.2
    assert location_fit(("Boston, MA, United States",), "unknown", remote_only)[0] == 0.2
