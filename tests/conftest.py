"""Shared fixtures: a throwaway Postgres database per test module."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from jobops.db import upgrade
from jobops.settings import Settings, get_settings

PROMPTS = Path(__file__).parent / "fixtures" / "role_tailoring" / "prompts"


def forget_the_env_file() -> None:
    """Tests see the default settings, not the ones in a developer's .env, which change what
    the code does (a token, retention days). Only the database login is taken from it."""
    mine = Settings()
    for name in Settings.model_fields:
        if name.startswith("postgres_"):
            os.environ.setdefault(name.upper(), str(getattr(mine, name)))
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()


forget_the_env_file()


@pytest.fixture(autouse=True)
def made_up_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short made-up role prompts: the real ones are only on their owner's computer."""
    monkeypatch.setattr("jobops.role_tailoring.prompts.prompts_dir", lambda: PROMPTS)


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
        if os.environ.get("CI"):  # skipped tests would look like a green pipeline
            raise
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
