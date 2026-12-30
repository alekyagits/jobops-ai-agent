"""The whole app, started as on a server, with one made-up person who looks for a job.

These tests are not part of ``make test``: they need a browser. See ``make test-browser``.
"""

from __future__ import annotations

import copy
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from person import BACKEND, DEVOPS, EMAIL, PASSWORD, Person
from playwright.sync_api import ConsoleMessage, Error, Page
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from authenticator import SECRET_KEY
from jobops.accounts import invite
from jobops.db.models import (
    BaseResume,
    ExperienceEntry,
    Posting,
    Profile,
    RoleResume,
    SignInTry,
    User,
    UserPassword,
)
from jobops.passwords import hash_password
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import ResumeDetails, sync_profiles
from jobops.role_tailoring.guards import Locked, guard
from jobops.scoring.prescore import score_stale

ROOT = Path(__file__).parents[2]
START_WITHIN = 30.0
RESUME: dict[str, Any] = json.loads(
    (ROOT / "tests/fixtures/role_tailoring/devops_answer.json").read_text(encoding="utf-8")
)["resume"]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def address(engine: Engine, db_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Where the app answers. It runs in a process of its own, away from any .env file."""
    folder, port = tmp_path_factory.mktemp("app"), _free_port()
    url = f"http://127.0.0.1:{port}"
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("JOBOPS_", "OTEL_"))}
    env = kept | {
        "DATABASE_URL": db_url,
        "JOBOPS_APP_URL": url,
        "JOBOPS_SECRET_KEY": SECRET_KEY,
        "JOBOPS_MCP_TOKEN": "test-token-" + "x" * 32,
        # Switches the password on. No test asks for an email, and this host does not exist
        "JOBOPS_SMTP_HOST": "smtp.invalid",
        "JOBOPS_SMTP_USER": "jobops@example.com",
        "JOBOPS_SMTP_PASSWORD": "test-app-password",
    }
    command = [sys.executable, "-m", "uvicorn", "jobops.web.app:app", "--port", str(port)]
    log = folder / "app.log"
    with log.open("wb") as out:
        app = subprocess.Popen(command, cwd=folder, env=env, stdout=out, stderr=out)  # noqa: S603
        try:
            _wait_for(app, url, log)
            yield url
        finally:
            app.terminate()
            app.wait(10)


def _wait_for(app: subprocess.Popen[bytes], url: str, log: Path) -> None:
    late = time.monotonic() + START_WITHIN
    while time.monotonic() < late and app.poll() is None:
        try:
            if httpx2.get(f"{url}/healthz").status_code == 200:
                return
        except httpx2.TransportError:
            time.sleep(0.2)
    pytest.fail(f"the app did not start:\n{log.read_text(encoding='utf-8', errors='replace')}")


@pytest.fixture(scope="session")
def base_url() -> None:
    """The address is known per module, so the tests open full addresses."""


@pytest.fixture
def bela(page: Page, address: str, engine: Engine) -> Iterator[Person]:
    """One invited person with two scored jobs. Any error in the browser fails the test."""
    _wipe(engine)
    _fill(engine)
    page.set_default_timeout(10_000)
    errors: list[str] = []

    def said(message: ConsoleMessage) -> None:
        # Chrome also reports a refused form (400), which the tests check themselves. A script
        # that is missing (404) is an error
        if message.type == "error" and "status of 400" not in message.text:
            errors.append(message.text)

    def broke(error: Error) -> None:
        errors.append(str(error))

    page.on("console", said)
    page.on("pageerror", broke)
    yield Person(page, address, engine)
    _wipe(engine)
    assert not errors, errors


def _wipe(engine: Engine) -> None:
    with Session(engine) as s:
        # With the user go the profile, the applications and the resumes
        s.execute(delete(User).where(User.name != "owner"))
        for table in (Posting, SignInTry):
            s.execute(delete(table))
        s.commit()


def _fill(engine: Engine) -> None:
    now = datetime.now(UTC)
    invite(engine, "bela", EMAIL)
    sync_profiles(engine, [ROOT / "profiles" / "example.yaml"], user="bela")
    texts = {DEVOPS: "Run Kubernetes and Terraform.", BACKEND: "Write Python services."}
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id=title,
                company="Example Corp",
                title=title,
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                description_text=text,
                posted_at=now,
            )
            for title, text in texts.items()
        ],
    )
    score_stale(engine, now=now)
    with Session(engine) as s:
        user = s.scalars(select(User).where(User.name == "bela")).one()
        s.add(UserPassword(user_id=user.id, password_hash=hash_password(PASSWORD), changed_at=now))
        _add_resume(s, now)
        s.commit()


def _add_resume(s: Session, now: datetime) -> None:
    """A tailored resume for the DevOps job, so that the chat has something to change."""
    person = s.scalars(select(Profile)).one()
    job = s.scalars(select(Posting.id).where(Posting.title == DEVOPS)).one()
    facts = json.dumps({k: v for k, v in RESUME.items() if k != "header"})
    base = f"{person.name}\n{facts}"
    bank = s.scalars(select(ExperienceEntry)).all()
    locked = Locked(person.name, ResumeDetails.model_validate(person.resume), bank, base)
    made = guard({"resume": copy.deepcopy(RESUME)}, locked).data["resume"]
    mine: dict[str, Any] = {"profile_id": person.id, "role": "devops"}
    s.add(BaseResume(**mine, text=base, source_file="x", content_sha256="0" * 64))
    s.add(
        RoleResume(
            **mine,
            posting_id=job,
            status="ok",
            resume=made,
            extras={"match_report": {"keyword_coverage_percent": 50}},
            pages=1,
            region="india",
            agent="test-agent",
            model="test-model",
            created_at=now - timedelta(days=1),
        )
    )
