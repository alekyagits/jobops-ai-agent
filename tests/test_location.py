"""Location and work-mode parser (JOB-31): real-shaped samples, edge cases, never raising."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from jobops.postings import UNKNOWN_LOCATION, parse_location

SAMPLES: list[dict[str, Any]] = yaml.safe_load(
    (Path(__file__).parent / "fixtures" / "location" / "samples.yaml").read_text("utf-8")
)


@pytest.mark.parametrize(
    "sample", SAMPLES, ids=[f"{'|'.join(s['locations'])}+{s.get('workplace')}" for s in SAMPLES]
)
def test_samples(sample: dict[str, Any]) -> None:
    info = parse_location(sample["locations"], sample.get("workplace"))
    expect = sample["expect"]
    assert sorted(info.labels) == sorted(expect["labels"])
    assert info.work_mode == expect["mode"]
    assert info.remote_scope == expect["scope"]


def test_cities_are_canonical_and_deduped() -> None:
    info = parse_location(["Bangalore", "Bengaluru, India", "BLR"])
    assert info.labels == ("Bengaluru, India",)
    assert info.cities == ("Bengaluru",)


def test_source_flag_beats_location_words() -> None:
    assert parse_location(["Remote - India"], "hybrid").work_mode == "hybrid"
    assert parse_location(["Pune"], "unspecified").work_mode == "unknown"


def test_remote_anywhere_beats_remote_india() -> None:
    assert parse_location(["Remote - India", "Remote"]).remote_scope == "anywhere"


@pytest.mark.parametrize(
    ("description", "mode"),
    [
        ("We are hiring. This is a Hybrid role in Bangalore, reporting to the CTO.", "hybrid"),
        ("Candidates based in Gurugram for our hybrid working model.", "hybrid"),
        ("You will work 3 days a week from the office.", "hybrid"),
        ("We are a remote-first, async team.", "remote"),
        ("This role is fully remote within India.", "remote"),
        ("This is an onsite role at our Pune office.", "onsite"),
        ("Experience with remote debugging tools.", "unknown"),
        ("Our product helps hybrid cloud teams.", "unknown"),
        (None, "unknown"),
    ],
)
def test_description_phrases_set_mode(description: str | None, mode: str) -> None:
    assert parse_location(["Bengaluru"], None, description).work_mode == mode


def test_location_words_beat_description() -> None:
    info = parse_location(["Onsite in Bangalore"], None, "This is a hybrid role.")
    assert info.work_mode == "onsite"


@pytest.mark.parametrize(
    "locations", [[], [""], ["   "], [";;;"], ["\x00\x01"], ["Remote " * 5_000], ["-" * 10_000]]
)
def test_odd_input_never_raises(locations: list[str]) -> None:
    info = parse_location(locations, "weird", "x" * 1000)
    assert info.work_mode in ("onsite", "hybrid", "remote", "unknown")


def test_empty_is_unknown() -> None:
    assert parse_location([]) == UNKNOWN_LOCATION
    assert UNKNOWN_LOCATION.remote_scope is None


def test_internal_error_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    import jobops.postings.location as loc

    def boom(_raw: str) -> list[str]:
        raise RuntimeError("bad")

    monkeypatch.setattr(loc, "_split", boom)
    assert parse_location(["Bengaluru"]) is UNKNOWN_LOCATION
