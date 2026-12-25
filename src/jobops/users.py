"""Who uses JobOps, and a database connection that only sees one person's data (JOB-100).

Everything personal belongs to a ``app_user``: profiles, and through them scores, resumes,
notes and applications, and the emails of their mailbox. Job postings are shared, except one
that only another person added by hand.

Two layers keep people apart (ADR 0011):

1. The code looks up a profile among the person's own ones, never by its name alone.
2. ``engine_for`` gives an engine whose every transaction runs as the database role ``ROLE``
   for one person. Row-level security (migration 0024) then hides everyone else's rows from
   any query, also one that forgot to ask whose they are. Without a person it shows nothing.

The scheduled runs, migrations and backups work for everybody and use the plain engine.

With sign-in on, the session says who opens a page and the key says whose agent calls
(``jobops.accounts``, JOB-101). Otherwise, and for the mailbox, the tailor helper and
``make profiles``, it is ``JOBOPS_USER``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, Engine, event, select, text
from sqlalchemy.orm import Session

from jobops.db.models import User
from jobops.settings import get_settings

#: Can read what is shared, and what belongs to the person of the transaction.
ROLE = "jobops_person"
#: Roles belong to the whole database server, so another database may have made it already,
#: even at this very moment.
CREATE_ROLE = f"""
DO $$ BEGIN
    CREATE ROLE {ROLE} NOLOGIN;
EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;
END $$
"""
_OPTION = "jobops_user_id"


class UnknownUser(LookupError):
    """``JOBOPS_USER`` names nobody, or the user is gone."""


@dataclass(frozen=True)
class Person:
    """One user, with an engine for their data only."""

    id: int
    name: str
    engine: Engine


def current_person(engine: Engine) -> Person:
    """``JOBOPS_USER``: whom JobOps works for where nobody signs in."""
    name = get_settings().jobops_user
    with Session(engine) as s:
        user_id = find_user_id(s, name)
    return Person(user_id, name, engine_for(engine, user_id))


def person_of(engine: Engine, user_id: int) -> Person:
    """The user with this id, such as the one of an agent's key."""
    with Session(engine) as s:
        name = s.scalar(select(User.name).where(User.id == user_id))
    if name is None:
        raise UnknownUser("this user does not exist any more")
    return Person(user_id, name, engine_for(engine, user_id))


def find_user_id(s: Session, name: str) -> int:
    user_id = s.scalar(select(User.id).where(User.name == name))
    if user_id is None:
        raise UnknownUser(f"JOBOPS_USER is {name!r}, but there is no such user")
    return user_id


def engine_for(engine: Engine, user_id: int) -> Engine:
    """The same connections, but every transaction sees only this person's data."""
    return engine.execution_options(**{_OPTION: user_id})


def create_role(conn: Connection) -> None:
    """Before a backup is restored: a dump grants rights to the role but does not hold it."""
    conn.execute(text(CREATE_ROLE))


@event.listens_for(Engine, "begin")
def _become_the_person(conn: Connection) -> None:
    user_id = conn.get_execution_options().get(_OPTION)
    if user_id is None:
        return
    raw: Any = conn.connection.driver_connection
    if raw.autocommit:  # SET LOCAL would do nothing, and the query would see everything
        raise RuntimeError("a person's data cannot be read in autocommit mode")
    # Both end with the transaction, so nothing is left on a connection used again.
    with raw.cursor() as cursor:
        cursor.execute(f"SET LOCAL ROLE {ROLE}")
        cursor.execute("SELECT set_config('jobops.user_id', %s, true)", (str(int(user_id)),))
