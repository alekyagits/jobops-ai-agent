"""Countries behind a flag (JOB-107): the default is India, exactly as before."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine

from jobops.postings.area import main, target_area
from jobops.settings import Settings, get_settings

INDIA = {"Bengaluru, India", "Hyderabad, India", "Remote, India"}
US = {"United States", "Remote, United States"}


@pytest.fixture(autouse=True)
def fresh_settings() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("regions", "area"),
    [
        (None, INDIA),
        ('["india"]', INDIA),
        ('["india", "us"]', INDIA | US),
        ('["us"]', US),
        ('["US", " us "]', US),
    ],
)
def test_the_regions_decide_what_is_stored(
    monkeypatch: pytest.MonkeyPatch, regions: str | None, area: set[str]
) -> None:
    if regions is not None:
        monkeypatch.setenv("JOBOPS_REGIONS", regions)
    assert target_area() == area


def test_the_order_does_not_matter() -> None:
    settings = Settings(jobops_regions=["us", "india"])
    assert [r.name for r in settings.regions] == ["india", "us"]
    assert [r.remote for r in settings.regions] == ["Remote, India", "Remote, United States"]


def test_named_places_win_over_the_regions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", '["Pune, India"]')
    assert target_area() == {"Pune, India"}


def test_compose_passes_unset_places_as_an_empty_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", "")
    assert target_area() == INDIA


@pytest.mark.parametrize(
    ("names", "problem"),
    [
        (["india", "mars"], "unknown region 'mars'; known: india, us"),
        ([], "no region is switched on"),
    ],
)
def test_a_wrong_region_stops_the_app_at_start(names: list[str], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        Settings(jobops_regions=names)


def test_show_names_the_regions(
    engine: Engine,
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("JOBOPS_REGIONS", '["us"]')
    main(["show"])
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "target area: Remote, United States; United States"
    assert [line.split(",")[0] for line in lines if line[0] != " "][1:] == ["india: off", "us: on"]
