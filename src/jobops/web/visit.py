"""Who is asking, for every page and button (JOB-100).

A handler gets a ``Visit`` and reads personal data only through it: its ``engine`` sees one
person's data, and ``?profile=`` in the address picks among their own profiles. Another
person's profile is answered like one that does not exist.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy import Engine

from jobops.scoring.ranking import ProfileChoice, list_profiles
from jobops.users import UnknownUser, current_person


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
    """The dependency that makes a ``Visit``. The sign-in will go here (JOB-101)."""

    def visit(request: Request) -> Visit:
        try:
            person = current_person(system)
        except UnknownUser as exc:
            raise HTTPException(403, str(exc)) from exc
        profiles = list_profiles(person.engine, person.id)
        slug = request.query_params.get("profile") or (profiles[0].slug if profiles else "")
        profile = next((p for p in profiles if p.slug == slug), None)
        return Visit(person.id, person.engine, profiles, profile)

    return visit
