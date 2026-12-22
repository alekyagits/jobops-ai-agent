"""Shared fixtures: a throwaway Postgres database per test module."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from jobops.db import upgrade
from jobops.settings import get_settings

PROMPTS = Path(__file__).parent / "fixtures" / "role_tailoring" / "prompts"


@pytest.fixture(autouse=True)
def made_up_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short made-up role prompts: the real ones are only on their owner's computer."""
    monkeypatch.setattr("jobops.role_tailoring.prompts.prompts_dir", lambda: PROMPTS)


@pytest.fixture(autouse=True)
def no_real_mcp_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never read the MCP token in a developer's .env; the token tests set their own."""
    monkeypatch.setenv("JOBOPS_MCP_TOKEN", "")


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    server_url = make_url(get_settings().sqlalchemy_url())
    admin = create_engine(server_url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    name = f"jobops_test_{uuid.uuid4().hex[:8]}"
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except OperationalError as err:
        admin.dispose()
        pytest.skip(f"Postgres not reachable (run `make up`): {err.orig}")
    try:
        yield server_url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="module")
def engine(db_url: str) -> Iterator[Engine]:
    upgrade("head", db_url)
    eng = create_engine(db_url)
    yield eng
    eng.dispose()
