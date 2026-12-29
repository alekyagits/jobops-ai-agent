"""What a company's email means (JOB-119). Every email here is made up."""

from __future__ import annotations

from pathlib import Path
from typing import cast, get_args

import pytest
import yaml

from jobops.db.models import JOB_EMAIL_KINDS
from jobops.mail_meaning import LEADS_TO, Kind, classify, suggest
from jobops.tracker import MOVES, Stage

EMAILS = Path(__file__).parent / "fixtures" / "job_emails"
#: File -> how many the rules get right. unseen.yaml was not used to write them, so its share
#: is the honest one. In first_try.yaml, a rejection that offers a call is left to the person.
RIGHT = {"examples": 28, "first_try": 22, "second_try": 24, "unseen": 19}


def results(name: str) -> list[tuple[str, Kind, str]]:
    """(right kind, kind found, subject) of every email in a file."""
    raw = yaml.safe_load((EMAILS / f"{name}.yaml").read_text("utf-8"))
    emails = cast("dict[str, list[dict[str, str]]]", raw)
    return [
        (kind, classify(e["subject"], e["text"]), e["subject"])
        for kind, group in emails.items()
        for e in group
    ]


@pytest.mark.parametrize("name", RIGHT)
def test_enough_emails_are_understood(name: str) -> None:
    wrong = [r for r in results(name) if r[0] != r[1]]
    assert len(results(name)) - len(wrong) >= RIGHT[name], wrong


@pytest.mark.parametrize("name", RIGHT)
def test_what_is_not_understood_is_unclear_and_never_something_else(name: str) -> None:
    """Above all, no rejection is called good news."""
    assert [r for r in results(name) if r[1] not in (r[0], "unclear")] == []


def test_every_file_has_every_kind() -> None:
    for name in RIGHT:
        assert {r[0] for r in results(name)} == set(get_args(Kind.__value__)), name


def test_bad_news_makes_good_news_doubtful() -> None:
    invitation = "We would like to invite you to an interview."
    assert classify("Update", invitation) == "interview"
    assert classify("Update", f"Unfortunately things changed. {invitation}") == "unclear"
    assert classify("Update", f"We chose someone else. {invitation}") == "unclear"


@pytest.mark.parametrize(
    "text",
    [
        "Thank you for applying! Our recruiters read every application. Next, you will have an "
        "interview with the team, and then a final interview.",
        "We received your application. The first step is a phone screen with a recruiter.",
        "Thanks for applying. Interviews are held by video, and a coding test comes first.",
    ],
)
def test_an_acknowledgement_that_tells_how_hiring_goes_is_no_invitation(text: str) -> None:
    assert classify("Thank you for applying to Example Corp", text) == "received"


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("We'd like to invite you to an interview.", "interview"),
        ("We would love to schedule a call with you. Please share your availability.", "interview"),
        ("Please complete the coding test within 5 days.", "assessment"),
    ],
)
def test_an_invitation_that_starts_with_thanks_is_still_one(text: str, kind: Kind) -> None:
    subject = "Thank you for applying to Example Corp"
    assert classify(subject, f"Thank you for applying. {text}") == kind


def test_older_emails_below_a_reply_are_not_read() -> None:
    older = "On Mon, 4 Jan 2027 at 10:00, Asha <a@mail.example> wrote:\n> We have an offer for you"
    text = f"This position has been filled.\n\n{older}\nWe are pleased to offer you the role."
    assert classify("Re: hello", text) == "rejection"


def test_apostrophes_and_line_breaks_do_not_matter() -> None:
    assert (
        classify("Update", "We won\u2019t be moving\nforward with your application.") == "rejection"
    )


@pytest.mark.parametrize("text", ["", " ", "\x00", "?!." * 5000, "we " * 50_000, "a\n" * 50_000])
def test_any_text_gets_an_answer(text: str) -> None:
    assert classify(text[:500], text) == "unclear"


def test_the_kinds_are_the_ones_the_database_allows() -> None:
    assert {*get_args(Kind.__value__), "other"} == set(JOB_EMAIL_KINDS)


@pytest.mark.parametrize(
    ("kind", "stage", "to"),
    [
        ("interview", "applied", "interviewing"),
        ("assessment", "applied", "interviewing"),
        ("rejection", "applied", "rejected"),
        ("rejection", "offer", "rejected"),
        ("offer", "interviewing", "offer"),
        ("interview", "interviewing", None),  # already there
        ("interview", "offer", None),  # never a step back
        ("received", "applied", None),
        ("unclear", "applied", None),
    ],
)
def test_the_stage_to_suggest(kind: Kind, stage: Stage, to: Stage | None) -> None:
    assert suggest(kind, stage) == to


def test_only_moves_the_tracker_allows_are_suggested() -> None:
    for stage in MOVES:
        for kind in LEADS_TO:
            to = suggest(kind, stage)
            assert to is None or to in MOVES[stage]
