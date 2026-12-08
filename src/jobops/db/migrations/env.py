"""Alembic environment: online migrations only, URL from the Alembic config or settings."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool

from jobops.db.models import Base
from jobops.settings import get_settings

config = context.config
url = config.get_main_option("sqlalchemy.url") or get_settings().sqlalchemy_url()

connectable = create_engine(url, poolclass=pool.NullPool)
with connectable.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        compare_type=True,
        # Procrastinate owns its tables; keep autogenerate from trying to drop them.
        include_name=lambda name, type_, _parent: (
            not (type_ == "table" and (name or "").startswith("procrastinate_"))
        ),
    )
    with context.begin_transaction():
        context.run_migrations()
