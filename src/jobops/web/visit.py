"""Who is asking, for every page and button (JOB-100).

A handler gets a ``Visit`` and reads personal data only through it: its ``engine`` sees one
person's data, and ``?profile=`` in the address picks among their own profiles. Another
person's profile is answered like one that does not exist.

With sign-in on, the person is the one whose session it is (JOB-101); a request without a
session goes to the sign-in page. Without sign-in, it is ``JOBOPS_USER``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy import Engine

from jobops.scoring.ranking import ProfileChoice, list_profiles
from jobops.settings import get_settings
from jobops.users import Person, UnknownUser, current_person, engine_for
from jobops.web.sign_in import ask_to_sign_in, session_of
from jobops.web.users import waiting_for


@dataclass(frozen=True)
class Visit:
    user_id: int
    engine: Engine
    profiles: list[ProfileChoice]
    profile: ProfileChoice | None  # the one asked for; without a name, the first

    @property
    def chosen(self) -> ProfileChoice:
        """The profile, or 404."""
        if self.profile is None:
            raise HTTPException(404)
        return self.profile


def visits(system: Engine) -> Callable[[Request], Visit]:
    """The dependency that makes a ``Visit``."""

    def who(request: Request) -> Person:
        if get_settings().sign_in_on:
            session = session_of(system, request)
            if session is None:
                raise ask_to_sign_in(request)
            user_id, name = session
            request.state.signed_in = name  # base.html shows it with the sign-out button
            request.state.waiting = waiting_for(system, user_id)
            return Person(user_id, name, engine_for(system, user_id))
        try:
            return current_person(system)
        except UnknownUser as exc:
            raise HTTPException(403, str(exc)) from exc

    def visit(request: Request) -> Visit:
        person = who(request)
        profiles = list_profiles(person.engine, person.id)
        slug = request.query_params.get("profile") or (profiles[0].slug if profiles else "")
        profile = next((p for p in profiles if p.slug == slug), None)
        return Visit(person.id, person.engine, profiles, profile)

    return visit
