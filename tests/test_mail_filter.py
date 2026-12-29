"""Which emails are about the person's own application (JOB-149). Every email is made up."""

from __future__ import annotations

import pytest

from jobops.mail_filter import about_application, worth_reading
from jobops.mail_matching import Applied, Email

JOBS = [Applied(1, "Example Corp", "Billing Platform Engineer")]
COMPANY = "Example Corp <noreply@email.example-corp.com>"


@pytest.mark.parametrize(
    "subject",
    [
        "What's new in Example",
        "What\u2019s new in Example",
        "Updates to our Terms and Privacy Policy",
        "Your invoice for December",
        "Verify your email address",
        "New sign-in to your account",
        "Introducing Example 5",
        "The December newsletter",
        "10 new jobs for you",
        "Job alert: Backend Engineer",
        "Example Corp is hiring",
    ],
)
def test_a_notice_is_not_even_read(subject: str) -> None:
    assert not worth_reading(Email(COMPANY, subject), JOBS)
    assert not about_application(Email(COMPANY, subject, "Thank you for applying."), JOBS)


@pytest.mark.parametrize(
    "text",
    [
        "Our app is faster now. Try it today.",
        "Join us for a live event. Apply for early access on our website.",
        "Thank you for your interest in our products.",
        "Your application has a new API key.",
        "",
    ],
)
def test_other_mail_from_a_company_applied_to_is_left_out(text: str) -> None:
    email = Email(COMPANY, "A note for you", text)
    assert worth_reading(email, JOBS)
    assert not about_application(email, JOBS)


@pytest.mark.parametrize(
    ("sender", "subject", "text"),
    [
        ("Example Corp Hiring Team <no-reply@example-corp.com>", "Thank you for applying", ""),
        ("Priya <priya@example-corp.com>", "Hello", "I'm a technical recruiter at Example Corp."),
        ("careers@example-corp.com", "Hello", ""),
        ("no-reply@us.greenhouse-mail.io", "Hello", "Example Corp"),
        (COMPANY, "Your application to Example Corp", "Hi"),
        (COMPANY, "Update on your application: Billing Platform Engineer", "Hi"),
        (COMPANY, "Billing Platform Engineer", "Hi"),
        (COMPANY, "Example Corp", "We have reviewed your application."),
        (COMPANY, "Example Corp", "You recently applied for a role with us."),
        (COMPANY, "Example Corp", "We went ahead with other candidates."),
        (COMPANY, "Example Corp", "This position has been filled."),
        (COMPANY, "Example Corp", "We would like to invite you to an interview."),
        (COMPANY, "Example Corp", "About the Billing Platform Engineer opening."),
        (COMPANY, "Next steps", ""),  # its text could not be read
    ],
)
def test_an_email_about_the_application_stays(sender: str, subject: str, text: str) -> None:
    email = Email(sender, subject, text)
    assert worth_reading(email, JOBS)
    assert about_application(email, JOBS)
