"""Migrations and models against a real, throwaway Postgres database.

Needs a reachable Postgres: the compose `db` service locally (`make up`), or a CI
service. Each test session creates its own database and drops it at the end.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from jobops.db import Company, RawFetch, Run, alembic_config, upgrade
from jobops.settings import Settings, get_settings, to_psycopg_url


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


def test_upgrade_head_creates_tables(engine: Engine) -> None:
    tables = set(inspect(engine).get_table_names())
    assert {"company", "run", "raw_fetch", "alembic_version"} <= tables
    assert "procrastinate_jobs" in tables


def test_round_trip(engine: Engine) -> None:
    with Session(engine) as s:
        acme = Company(name="Acme", ats="greenhouse", board_slug="acme", careers_url="https://x")
        run = Run(trigger="manual", counts={"greenhouse": {"fetched": 1, "new": 1, "errors": 0}})
        s.add_all([acme, run])
        s.flush()
        s.add(
            RawFetch(
                run_id=run.id,
                company_id=acme.id,
                source="greenhouse",
                url="https://boards-api.greenhouse.io/v1/boards/acme/jobs",
                status_code=200,
                content_type="application/json",
                body="{}",
                body_sha256="0" * 64,
            )
        )
        s.commit()

        stored = s.scalars(select(Run).where(Run.id == run.id)).one()
        assert stored.status == "running"
        assert stored.counts["greenhouse"]["fetched"] == 1
        assert len(stored.raw_fetches) == 1
        assert acme.watchlist is True

        s.delete(stored)
        s.commit()
        assert s.scalars(select(RawFetch)).all() == []


def test_check_constraints(engine: Engine) -> None:
    with Session(engine) as s:
        s.add(Company(name="Bad", ats="workday"))
        with pytest.raises(IntegrityError):
            s.commit()


def test_downgrade_to_base_and_back(db_url: str, engine: Engine) -> None:
    from alembic import command

    cfg = alembic_config(db_url)
    command.downgrade(cfg, "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    command.upgrade(cfg, "head")
    assert "procrastinate_jobs" in inspect(engine).get_table_names()


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgresql://u:p@db:5432/j", "postgresql+psycopg://u:p@db:5432/j"),
        ("postgres://u:p@db/j", "postgresql+psycopg://u:p@db/j"),
        ("postgresql+psycopg://u:p@db/j", "postgresql+psycopg://u:p@db/j"),
    ],
)
def test_to_psycopg_url(given: str, expected: str) -> None:
    assert to_psycopg_url(given) == expected


def test_url_from_parts_escapes_password() -> None:
    s = Settings(_env_file=None, database_url=None, postgres_password="p@ss/w%rd")  # noqa: S106  # pyright: ignore[reportCallIssue]
    assert s.sqlalchemy_url() == "postgresql+psycopg://jobops:p%40ss%2Fw%25rd@127.0.0.1:5433/jobops"
