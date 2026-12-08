"""Procrastinate task-queue schema, in the same database.

Applies the schema SQL shipped with the installed Procrastinate version. Later
Procrastinate upgrades add their own migration revisions here.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08
"""

from collections.abc import Sequence
from typing import cast

import psycopg
from alembic import op
from procrastinate.schema import SchemaManager

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _run_raw(sql: str) -> None:
    """Run SQL on the driver cursor with no parameters, so neither SQLAlchemy (colons)
    nor psycopg (percent signs) tries to read placeholders in it."""
    driver_conn = op.get_bind().connection.driver_connection
    assert isinstance(driver_conn, psycopg.Connection)  # noqa: S101 - psycopg is our driver
    conn = cast("psycopg.Connection[tuple[object, ...]]", driver_conn)
    with conn.cursor() as cur:
        cur.execute(sql.encode())


def upgrade() -> None:
    _run_raw(SchemaManager.get_schema())


def downgrade() -> None:
    _run_raw(
        """
        DO $$
        DECLARE r record;
        BEGIN
            FOR r IN SELECT tablename FROM pg_tables
                     WHERE schemaname = current_schema() AND tablename LIKE 'procrastinate%'
            LOOP
                EXECUTE format('DROP TABLE IF EXISTS %I CASCADE', r.tablename);
            END LOOP;
            FOR r IN SELECT p.oid::regprocedure AS sig FROM pg_proc p
                     JOIN pg_namespace n ON n.oid = p.pronamespace
                     WHERE n.nspname = current_schema() AND p.proname LIKE 'procrastinate%'
            LOOP
                EXECUTE format('DROP FUNCTION IF EXISTS %s CASCADE', r.sig);
            END LOOP;
            FOR r IN SELECT t.typname FROM pg_type t
                     JOIN pg_namespace n ON n.oid = t.typnamespace
                     WHERE n.nspname = current_schema() AND t.typname LIKE 'procrastinate%'
                       AND t.typtype IN ('e', 'c', 'd')
            LOOP
                EXECUTE format('DROP TYPE IF EXISTS %I CASCADE', r.typname);
            END LOOP;
        END $$;
        """
    )
