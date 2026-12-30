"""A made-up person who uses JobOps in a browser."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from playwright.sync_api import Page
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from authenticator import key_on
from jobops.db.models import Posting, RoleResume
from jobops.second_step import code_at, step_of

EMAIL, PASSWORD = "bela@example.com", "violin tram pebble"
DEVOPS, BACKEND = "DevOps Engineer", "Backend Software Engineer"


@dataclass
class Person:
    """Bela, at the browser."""

    page: Page
    address: str
    engine: Engine

    def open(self, path: str = "/") -> None:
        self.page.goto(self.address + path)

    def give_password(self, password: str = PASSWORD) -> None:
        self.open("/sign-in")
        self.page.get_by_label("Email address").fill(EMAIL)
        self.page.get_by_role("textbox", name="JobOps password").fill(password)
        self.page.get_by_role("button", name="Sign in", exact=True).click()

    def connect_app(self) -> list[str]:
        """Connect an authenticator app at the first sign-in. Returns the backup codes."""
        self.page.get_by_role("heading", name="Connect your authenticator app").wait_for()
        code = code_at(key_on(self.page.content()), step_of(datetime.now(UTC)))
        self.page.get_by_label("Code from the app").fill(code)
        self.page.get_by_role("button", name="Connect").click()
        self.page.get_by_role("heading", name="Save your backup codes").wait_for()
        codes = self.page.locator("ul.codes li").all_inner_texts()
        self.page.get_by_role("link", name="I saved them").click()
        return codes

    def sign_in(self) -> list[str]:
        self.give_password()
        return self.connect_app()

    def job_id(self, title: str = DEVOPS) -> int:
        with Session(self.engine) as s:
            return s.scalars(select(Posting.id).where(Posting.title == title)).one()

    def summary(self) -> str:
        """The summary of the tailored resume, as saved."""
        with Session(self.engine) as s:
            return s.scalars(select(RoleResume)).one().resume["summary"]
