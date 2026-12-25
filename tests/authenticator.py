"""Plays the authenticator app of a user in tests (JOB-123)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, update
from sqlalchemy.orm import Session

from jobops.db.models import Authenticator
from jobops.second_step import _open, code_at, step_of  # pyright: ignore[reportPrivateUsage]

#: Not a secret: only for tests
SECRET_KEY = "dGVzdC1vbmx5LXRlc3Qtb25seS10ZXN0LW9ubHktMTI="  # noqa: S105 # gitleaks:allow
CODE_PAGE = "/sign-in/code"


def key_on(page: str) -> str:
    """The key to type into the app, from the page that shows it."""
    found = re.search(r'class="key">([A-Z2-7 ]+)<', page)
    assert found, page
    return found[1].replace(" ", "")


def second_step(client: TestClient, engine: Engine, now: datetime | None = None) -> Any:
    """Connect an app, or type its code. Ends with the answer of a signed-in browser."""
    now = now or datetime.now(UTC)
    page = client.get(CODE_PAGE)
    assert page.status_code == 200, page.text
    if 'class="key"' in page.text:
        code = code_at(key_on(page.text), step_of(now))
        shown = client.post(CODE_PAGE, data={"code": code})
        assert "Save your backup codes" in shown.text
        return client.get("/sign-in")
    with Session(engine) as s:
        # as if the last code was long ago
        user_id = s.execute(
            update(Authenticator).values(last_step=0).returning(Authenticator.user_id)
        ).all()
        s.commit()
        secrets = [_open(s.get_one(Authenticator, row[0]).secret) for row in user_id]
    for secret in secrets:
        done = client.post(CODE_PAGE, data={"code": code_at(secret, step_of(now))})
        if done.status_code == 303:
            return done
    raise AssertionError("no code was right")
