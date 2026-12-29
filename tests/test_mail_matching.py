"""Matching a company's email to an application (JOB-118). Every email here is made up."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from jobops.mail_matching import Applied, Email, acknowledged, match, original

BACKEND = Applied(1, "Example Corp", "Backend Engineer")
SENIOR = Applied(2, "Example Corp", "Senior Backend Engineer")
DEVOPS = Applied(3, "Example Corp", "DevOps Engineer (Kubernetes)")
OTHER = Applied(4, "Sample Data", "Backend Engineer")
PLAIN_WORD = Applied(5, "Glance", "Data Engineer")
ONE_EACH = [BACKEND, OTHER, PLAIN_WORD]

VIA_SYSTEM = "no-reply@us.greenhouse-mail.io"


def ids(
    sender: str, subject: str = "", text: str = "", applied: list[Applied] | None = None
) -> list[int]:
    jobs = ONE_EACH if applied is None else applied
    return [a.id for a in match(Email(sender, subject, text), jobs)]


@pytest.mark.parametrize(
    "sender",
    [
        "jobs@example-corp.com",
        "Priya <priya@mail.examplecorp.co.in>",
        "Example Corp Hiring Team <no-reply@hire.lever.co>",
        "EXAMPLE CORP <x@unknown.example>",
        "careers@examplecorp.keka.com",
        "talent@example.com",  # "Corp" is often left out
    ],
)
def test_the_sender_names_the_company(sender: str) -> None:
    assert ids(sender, "Update") == [1]


def test_an_ending_like_ai_may_be_missing_from_the_domain() -> None:
    jobs = [Applied(1, "Samples AI", "ML Engineer"), Applied(2, "Io AI", "ML Engineer")]
    assert ids("hr@samples.ai", applied=jobs) == [1]
    assert ids("hr@io.dev", applied=jobs) == []  # too short to mean the company


@pytest.mark.parametrize(
    "sender",
    [
        "Security <alerts@account.example>",
        "x@examplecorp.phishing.example",  # their domain, with the company's name in front
        "x@myexamplecorp.com",
        "Exampleton Corporation <x@unknown.example>",
        "",
        "not an address",
    ],
)
def test_other_senders_match_nothing(sender: str) -> None:
    assert ids(sender, "Hello", "Example Corp and Sample Data and Glance") == []


def test_through_a_job_system_the_subject_then_the_text_count() -> None:
    assert ids(VIA_SYSTEM, "Thank you for applying to Sample Data") == [4]
    assert ids(VIA_SYSTEM, "Your application", "Thanks for your interest in Example Corp.") == [1]
    # The subject is the stronger sign: the text may name other companies.
    assert ids(VIA_SYSTEM, "Sample Data: update", "We compete with Example Corp") == [4]


def test_an_unknown_sender_needs_a_subject_about_an_application() -> None:
    assert ids("no-reply@unknown.example", "Your application to Example Corp") == [1]
    assert ids("news@unknown.example", "Example Corp or Sample Data: who wins?") == []
    assert ids("news@unknown.example", "Your application", "Example Corp") == []


def test_a_company_named_like_a_word_needs_its_capital() -> None:
    assert ids(VIA_SYSTEM, "Your application at a glance") == []
    assert ids(VIA_SYSTEM, "Your application to Glance") == [5]


def test_several_jobs_at_one_company_are_told_apart_by_title() -> None:
    jobs = [BACKEND, SENIOR, DEVOPS, OTHER]
    sender = "jobs@examplecorp.com"
    assert ids(sender, "DevOps Engineer - Kubernetes: next steps", applied=jobs) == [3]
    assert ids(sender, "Sr. Backend Engineer", applied=jobs) == [2]  # not the Backend one too
    assert ids(sender, "Hello", "You applied for Backend Engineer.", applied=jobs) == [1]
    both = "Backend Engineer and Senior Backend Engineer"
    assert ids(sender, both, applied=jobs) == [1, 2]


def test_without_a_title_the_person_chooses_among_that_company_only() -> None:
    jobs = [BACKEND, SENIOR, DEVOPS, OTHER]
    assert ids("jobs@examplecorp.com", "Your application", applied=jobs) == [1, 2, 3]
    twice = [BACKEND, Applied(9, "Example Corp", "Backend engineer")]  # one title, two cities
    assert ids("jobs@examplecorp.com", "Backend Engineer", applied=twice) == [1, 9]


GMAIL = """See below

---------- Forwarded message ---------
From: *Example Corp* <no-reply@hire.lever.co>
Date: Wed, 23 Dec 2026 at 10:00
Subject: Your application for Backend
To: <me@mail.example>

Hello, From: Sample Data <jobs@sampledata.com>
"""
APPLE = """
Begin forwarded message:

> From: Example Corp <jobs@examplecorp.com>
> Subject: Interview
"""


@pytest.mark.parametrize(
    ("text", "subject"), [(GMAIL, "Your application for Backend"), (APPLE, "Interview")]
)
def test_a_forwarded_email_counts_as_the_companys(text: str, subject: str) -> None:
    mine = Email("Me <me@mail.example>", f"Fwd: {subject}", text)
    found = original(mine)
    assert "Example Corp" in found.sender
    assert found.subject == subject
    assert [a.id for a in match(mine, ONE_EACH)] == [1]


def test_only_a_forwarded_email_is_read_that_way() -> None:
    reply = Email("Sample Data <jobs@sampledata.com>", "Re: hello", GMAIL)
    assert original(reply) == reply
    assert [a.id for a in match(reply, ONE_EACH)] == [4]
    without = Email("me@mail.example", "Fwd: hello", "no forwarded part")
    assert original(without) == without


def test_nothing_applied_matches_nothing() -> None:
    assert ids("jobs@examplecorp.com", "Your application", applied=[]) == []


NOON = datetime(2027, 1, 4, 12, 0, tzinfo=UTC)


def picked(*hours: float | None) -> list[int]:
    """Ids of the jobs, marked as applied this many hours from the acknowledgement."""
    jobs = [
        Applied(n, "Example Corp", f"Job {n}", None if h is None else NOON + timedelta(hours=h))
        for n, h in enumerate(hours)
    ]
    return [a.id for a in acknowledged(NOON, jobs)]


def test_an_acknowledgement_belongs_to_the_application_of_that_time() -> None:
    assert picked(-72, -0.1) == [1]
    assert picked(2, -90) == [0]  # marked as applied a little later
    assert picked(-0.1, -0.2) == [0, 1]  # applied to both at once
    assert picked(-72, -300) == [0, 1]  # none is close
    assert picked(-0.1, None) == [0, 1]
    assert picked(-300) == [0]
    assert picked() == []
