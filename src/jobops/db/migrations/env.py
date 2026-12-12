"""Alembic environment: online migrations only, URL from the Alembic config or settings."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.schema import SchemaItem

from jobops.db.models import Base
from jobops.settings import get_settings

#: Procrastinate creates and owns these objects (migration 0002); they are not in the models.
OWNED_BY_PROCRASTINATE = "procrastinate"


def _procrastinate(name: str | None) -> bool:
    return (name or "").startswith(OWNED_BY_PROCRASTINATE)


def include_name(name: str | None, type_: str, _parent: Mapping[Any, str | None]) -> bool:
    """Skip Procrastinate's tables when reading the database."""
    return not (type_ == "table" and _procrastinate(name))


def include_object(
    obj: SchemaItem, name: str | None, type_: str, _reflected: bool, _compare_to: object
) -> bool:
    """Skip Procrastinate's tables, indexes, constraints and types, from either side."""
    if _procrastinate(name):
        return False
    table = getattr(obj, "table", None)
    return not (table is not None and _procrastinate(getattr(table, "name", None)))


config = context.config
url = config.get_main_option("sqlalchemy.url") or get_settings().sqlalchemy_url()

connectable = create_engine(url, poolclass=pool.NullPool)
with connectable.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        compare_type=True,
        include_name=include_name,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()
