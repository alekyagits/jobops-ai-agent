"""Experience-range parser (JOB-30): real-shaped samples, edge cases, never raising."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from jobops.postings import UNKNOWN, ExperienceRange, parse_experience

SAMPLES: list[dict[str, Any]] = yaml.safe_load(
    (Path(__file__).parent / "fixtures" / "experience" / "samples.yaml").read_text("utf-8")
)


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["text"][:40] for s in SAMPLES])
def test_samples(sample: dict[str, Any]) -> None:
    lo, hi = sample["expect"]
    assert parse_experience(sample["text"]) == ExperienceRange(lo, hi)


@pytest.mark.parametrize("text", [None, "", "   ", "\n\n"])
def test_empty_is_unknown(text: str | None) -> None:
    assert parse_experience(text) is UNKNOWN
    assert not UNKNOWN.known


@pytest.mark.parametrize(
    "text",
    [
        "�" * 50,
        "- - + + years years 99999999 to years",
        "years " * 10_000,
        "1" * 100_000 + " years",
        "\x00\x01 3 years \x02",
        "5 - 2 years",  # backwards range
        "40+ years of experience",  # not a real requirement
    ],
)
def test_garbage_never_raises(text: str) -> None:
    result = parse_experience(text)
    assert isinstance(result, ExperienceRange)


def test_backwards_and_huge_ranges_are_dropped() -> None:
    assert parse_experience("5 - 2 years") is UNKNOWN
    assert parse_experience("40+ years of experience") is UNKNOWN


def test_internal_error_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    import jobops.postings.experience as exp

    def boom(_text: str) -> list[ExperienceRange]:
        raise RuntimeError("bad")

    monkeypatch.setattr(exp, "_candidates", boom)
    assert parse_experience("3 years") is UNKNOWN


def test_title_and_description_combine() -> None:
    assert parse_experience("Senior Engineer (5+ yrs)", "2+ years with Go") == ExperienceRange(
        5, None
    )


def test_months_need_an_experience_word() -> None:
    assert parse_experience("6 months experience in sales") == ExperienceRange(0.5, None)
    assert parse_experience("Paid 6 months onboarding programme") is UNKNOWN


def test_money_is_not_experience() -> None:
    assert parse_experience("Budget of $5 years") is UNKNOWN
