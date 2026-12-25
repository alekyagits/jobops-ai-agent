"""US places (JOB-108): one label however they are written, and no country mistaken for a state."""

from __future__ import annotations

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, text

from jobops.db import alembic_config
from jobops.postings import parse_location
from jobops.postings.area import canonical_label
from jobops.postings.dedupe import job_key


def us(*places: str) -> list[str]:
    return [f"{place}, United States" for place in places]


@pytest.mark.parametrize(
    ("raw", "labels"),
    [
        # A city and its state
        ("Austin, TX", us("Austin, TX")),
        ("Austin, Texas", us("Austin, TX")),
        ("Austin, TX, USA", us("Austin, TX")),
        ("Austin, Texas, United States of America", us("Austin, TX")),
        ("US-TX-Austin", us("Austin, TX")),
        ("US-IL-Chicago-MSO", us("Chicago, IL")),
        ("Raleigh, US, North Carolina", us("Raleigh, NC")),
        ("US - Culver City, California, United States", us("Culver City, CA")),
        ("Denver, Colorado, United States, AMER", us("Denver, CO")),
        ("Hybrid in Santa Clara or Mountain View, CA", us("Santa Clara, CA", "Mountain View, CA")),
        # New York and Washington are both a city and a state
        ("New York", us("New York, NY")),
        ("New York, New York", us("New York, NY")),
        ("NYC", us("New York, NY")),
        ("Washington, D.C.", us("Washington, DC")),
        ("Washington DC", us("Washington, DC")),
        ("Washington, District of Columbia, United States", us("Washington, DC")),
        ("Washington, United States", us("Washington")),
        ("Seattle, Washington", us("Seattle, WA")),
        ("Vancouver, Washington, United States", us("Vancouver, WA")),
        # Lists of cities
        (
            "San Francisco, New York, Seattle",
            us("San Francisco, CA", "New York, NY", "Seattle, WA"),
        ),
        ("SF, SEA, NYC", us("San Francisco, CA", "Seattle, WA", "New York, NY")),
        ("San Francisco, CA | New York City, NY", us("San Francisco, CA", "New York, NY")),
        # A city, a state or the country alone
        ("Seattle", us("Seattle, WA")),
        ("Lewes, United States", us("Lewes")),
        ("Texas", us("Texas")),
        ("Texas, United States or America", us("Texas")),
        ("US", ["United States"]),
        ("U.S.", ["United States"]),
        ("U.S.A.", ["United States"]),
        ("West Coast - United States", ["United States"]),
        # Remote: within the country, or within the states it names
        ("US-Remote", us("Remote")),
        ("Remote - US", us("Remote")),
        ("Remote (United States)", us("Remote")),
        ("Anywhere in the US", us("Remote")),
        ("US - Remote (PT/ET)", us("Remote")),
        ("Remote: West Coast US", us("Remote")),
        ("Remote - TX", us("Remote, TX")),
        ("Remote-US-CA", us("Remote, CA")),
        ("California, USA, Remote", us("Remote, CA")),
        ("Remote - Chicago", us("Remote, IL")),
        # Indiana is not India, and IN is rarely Indiana
        ("Indianapolis, IN", us("Indianapolis, IN")),
        ("US-IN-Carmel", us("Carmel, IN")),
        ("Bloomington, Indiana", us("Bloomington, IN")),
        ("Bengaluru, IN", ["Bengaluru, India"]),
        ("IN-Bangalore-MSO", ["Bengaluru, India"]),
        ("Vadodara, IN", ["Vadodara, IN"]),
        # The same codes in other countries
        ("Toronto, CA", ["Toronto, CA"]),
        ("CA - Canada", ["CA - Canada"]),
        ("CA-Ontario-Toronto", ["CA-Ontario-Toronto"]),
        ("Berlin, DE", ["Berlin, DE"]),
        ("DE-Berlin", ["DE-Berlin"]),
        ("Remote, DE, Germany", ["Remote, DE, Germany"]),
        ("Tel Aviv, IL", ["Tel Aviv, IL"]),
        ("Perth, WA", ["Perth, WA"]),
        ("Remote, CO, Colombia", ["Remote, CO, Colombia"]),
        # Not clear, so left alone
        ("CA", ["CA"]),
        ("Dublin", ["Dublin"]),
        ("Cambridge", ["Cambridge"]),
        ("London, UK", ["London, UK"]),
        ("North America", ["North America"]),
    ],
)
def test_one_label_for_each_place(raw: str, labels: list[str]) -> None:
    assert list(parse_location([raw]).labels) == labels


def test_a_label_reads_as_itself() -> None:
    labels = [*us("Austin, TX", "Texas", "Remote", "Remote, TX", "Washington, DC"), "United States"]
    assert list(parse_location(labels).labels) == labels


def test_a_remote_job_listed_in_a_city_is_open_to_the_country() -> None:
    info = parse_location(["San Francisco, CA"], "remote")
    assert (info.labels, info.remote_scope) == (("Remote, United States",), "us")


def test_the_target_area_takes_the_short_form() -> None:
    assert canonical_label("Austin,  TX") == "Austin, TX, United States"
    assert canonical_label("Remote, Anywhere") == "Remote, Anywhere"


def test_stored_jobs_keep_their_identity(db_url: str) -> None:
    """The migration relabels them, so that the next run finds them again."""
    config = alembic_config(db_url)
    command.downgrade(config, "base")
    command.upgrade(config, "0022")
    engine = create_engine(db_url)
    jobs = {
        "both": ["Bengaluru, India", "San Francisco, California"],
        "india": ["Bengaluru, India"],
        "other": ["Bengaluru, India", "Dublin, Ireland"],
        # The same job stored twice, in two spellings
        "twin": ["Bengaluru, India", "Austin, Texas"],
        "Twin": ["Bengaluru, India", "Austin, TX, United States"],
    }
    try:
        with engine.begin() as conn:
            for title, places in jobs.items():
                conn.execute(
                    text(
                        "INSERT INTO posting"
                        " (fingerprint, company_name, title, locations, apply_url)"
                        " VALUES (:key, 'Example Corp', :title, :places, 'https://example.com')"
                    ),
                    {
                        "key": job_key("Example Corp", title, places),
                        "title": title,
                        "places": places,
                    },
                )
        before = stored(engine)
        command.upgrade(config, "head")
        after = stored(engine)
    finally:
        engine.dispose()

    labels = ["Bengaluru, India", "San Francisco, CA, United States"]
    assert after["both"] == (before["both"][0], job_key("Example Corp", "both", labels), labels)
    assert {t: after[t] for t in after if t != "both"} == {
        t: before[t] for t in before if t != "both"
    }


def stored(engine: Engine) -> dict[str, tuple[int, str, list[str]]]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT title, id, fingerprint, locations FROM posting")).all()
    return {row.title: (row.id, row.fingerprint, list(row.locations)) for row in rows}
