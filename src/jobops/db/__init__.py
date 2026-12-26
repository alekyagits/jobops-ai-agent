"""Database models, engine and migrations."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine

from jobops.db.models import Base, Company, Posting, PostingSource, RawFetch, Run
from jobops.settings import get_settings

__all__ = [
    "Base",
    "Company",
    "Posting",
    "PostingSource",
    "RawFetch",
    "Run",
    "alembic_config",
    "make_engine",
    "upgrade",
]

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def make_engine(url: str | None = None) -> Engine:
    # Without the values of a failed query: they can be personal, and errors go to the log
    return create_engine(
        url or get_settings().sqlalchemy_url(), pool_pre_ping=True, hide_parameters=True
    )


def alembic_config(url: str | None = None) -> Config:
    """Alembic config built in code, so migrations ship inside the package and run
    the same way from the repo, the container and tests."""
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    # ConfigParser treats % as interpolation; escape it in passwords.
    cfg.set_main_option(
        "sqlalchemy.url", (url or get_settings().sqlalchemy_url()).replace("%", "%%")
    )
    return cfg


def upgrade(revision: str = "head", url: str | None = None) -> None:
    command.upgrade(alembic_config(url), revision)
