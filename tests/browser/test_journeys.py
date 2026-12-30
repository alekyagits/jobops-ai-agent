"""What a person does with JobOps, in a real browser: sign in, search, track, change a resume."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from person import BACKEND, DEVOPS, Person
from playwright.sync_api import expect

from jobops.tailor_helper import chat_once

pytestmark = pytest.mark.browser

SHORT = "DevOps Engineer with Kubernetes work."


def test_signing_in_takes_a_password_and_a_code(bela: Person) -> None:
    page = bela.page
    jobs = page.locator("#results ol.jobs")
    bela.open("/tracker")
    expect(page.get_by_role("heading", name="Sign in to JobOps")).to_be_visible()

    bela.give_password("not the password")
    expect(page.get_by_role("alert")).to_contain_text("password is wrong")

    bela.give_password()
    codes = bela.connect_app()
    expect(jobs).to_contain_text(DEVOPS)

    page.locator("details.menu > summary").click()
    page.get_by_role("button", name="Sign out").click()
    bela.give_password()
    expect(page.get_by_role("heading", name="Enter your code")).to_be_visible()
    bela.open("/")  # the password alone opens nothing
    expect(page).to_have_url(f"{bela.address}/sign-in")
    expect(jobs).to_have_count(0)

    bela.give_password()
    page.get_by_label("Code").fill(codes[0])
    page.get_by_role("button", name="Continue").click()
    expect(page.get_by_role("status")).to_contain_text(f"You have {len(codes) - 1} left")
    page.get_by_role("link", name="Go to your jobs").click()
    expect(jobs).to_contain_text(DEVOPS)


def test_searching_by_a_skill(bela: Person) -> None:
    page = bela.page
    bela.sign_in()
    jobs = page.locator("#results ol.jobs")
    expect(jobs.get_by_role("heading", name=BACKEND)).to_be_visible()

    page.get_by_role("combobox", name="Search by tool or service").press_sequentially("terraf")
    page.get_by_role("option", name="Terraform").click()
    expect(jobs.get_by_role("heading", name=BACKEND)).to_have_count(0)
    expect(jobs.get_by_role("heading", name=DEVOPS)).to_be_visible()
    expect(page.locator("#results .count")).to_contain_text("1 job matches Terraform")

    page.get_by_role("link", name="Terraform: remove from the search").click()
    expect(jobs.get_by_role("heading", name=BACKEND)).to_be_visible()


def test_following_an_application(bela: Person) -> None:
    page = bela.page
    bela.sign_in()
    row = page.locator(f"#job-{bela.job_id()}")
    row.get_by_role("button", name="Save").click()
    expect(page.locator("#toast")).to_contain_text("Saved to your tracker")
    page.locator("#toast").get_by_role("button", name="Undo").click()
    expect(row.get_by_role("button", name="Save")).to_have_attribute("aria-pressed", "false")

    row.get_by_role("button", name="Mark applied").click()
    expect(row.locator(".stage")).to_contain_text("Applied")

    page.get_by_role("link", name="Tracker", exact=True).first.click()
    card = page.locator(f"#card-{bela.job_id()}")
    expect(card.locator(".at .stage")).to_have_text("Applied")
    card.get_by_role("button", name=f"Interviewing: {DEVOPS}").click()
    expect(card.locator(".at .stage")).to_have_text("Interviewing")
    page.reload()  # it was saved, not only drawn
    expect(card.locator(".at .stage")).to_have_text("Interviewing")


def test_changing_a_resume_in_the_chat(bela: Person) -> None:
    page, before = bela.page, bela.summary()
    bela.sign_in()
    bela.open(f"/jobs/{bela.job_id()}")
    chat = page.get_by_role("region", name="Change this resume")
    chat.get_by_label("Your message").fill("Shorten the summary")
    chat.get_by_role("button", name="Send").click()
    expect(chat).to_contain_text("waiting for the helper")

    # The helper's part, with a made-up answer in place of the AI
    answer = json.dumps({"reply": "Shorter now.", "changes": {"summary": SHORT}})
    assert chat_once(bela.engine, lambda _: answer, lambda: datetime.now(UTC))

    expect(chat).to_contain_text("Shorter now.")  # the page asks again by itself
    expect(chat.locator("del")).to_have_text([before])
    expect(chat.locator("ins")).to_have_text([SHORT])
    assert bela.summary() == before  # nothing is saved before Apply

    chat.get_by_role("button", name="Apply").click()
    expect(chat).to_contain_text("Applied to your resume")
    assert bela.summary() == SHORT


def test_dark_mode_is_remembered(bela: Person) -> None:
    page = bela.page
    bela.open("/sign-in")
    page.get_by_role("button", name="Dark mode").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.reload()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
