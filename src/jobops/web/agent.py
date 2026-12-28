"""The Agent access page: each user makes and cancels the key of their own agent (JOB-102).

A key opens that person's data to whoever has it, so making one asks for a code from their
authenticator, and it is shown once. Cancelling asks for nothing: it can only make things
safer, and it may be urgent.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops.accounts import AccountError, cancel_key, key_made_at, new_key
from jobops.settings import get_settings
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.password import Values
from jobops.web.second_step import code_problem
from jobops.web.sign_in import ask_to_sign_in, session_of
from jobops.web.users import waiting_for

log = logging.getLogger(__name__)

AGENT = "/agent"


@dataclass(frozen=True)
class Me:
    id: int
    name: str


def helper_command(name: str | None) -> str:
    """What starts the tailor helper for this user. Without a key it works for ``JOBOPS_USER``."""
    own = name is None or name == get_settings().jobops_user
    return "make tailor-helper" if own else "make tailor-helper KEY=1"


def signed_in_user(system: Engine) -> Callable[[Request], Me]:
    """For pages about a user's own access: who opens them. Without sign-in there are none."""

    def signed_in(request: Request) -> Me:
        if not get_settings().sign_in_on:
            raise HTTPException(404)
        session = session_of(system, request)
        if session is None:
            raise ask_to_sign_in(request)
        user_id, name = session
        request.state.signed_in = name
        request.state.waiting = waiting_for(system, user_id)
        return Me(user_id, name)

    return signed_in


def agent_router(
    system: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["agent"], dependencies=[Depends(local_only)])
    posted = [Depends(own_page_only)]
    signed_in = signed_in_user(system)

    def page(
        request: Request,
        me: Me,
        key: str = "",
        notice: str = "",
        problem: str = "",
        status: int = 200,
    ) -> Response:
        settings = get_settings()
        return templates.TemplateResponse(
            request,
            "agent.html",
            {
                "key": key,
                "made_at": key_made_at(system, me.id),
                "address": f"{settings.jobops_app_url}/mcp",
                "agent": settings.jobops_agent,
                "notice": notice,
                "problem": problem,
            },
            status_code=status,
            headers=HEADERS,
        )

    @router.get(AGENT)
    def access(request: Request, me: Me = Depends(signed_in)) -> Response:  # pyright: ignore[reportUnusedFunction]
        return page(request, me)

    @router.post(f"{AGENT}/key", dependencies=posted)
    def make(request: Request, form: Values, me: Me = Depends(signed_in)) -> Response:  # pyright: ignore[reportUnusedFunction]
        problem, status = code_problem(system, me.id, form, clock())
        if problem:
            return page(request, me, problem=problem, status=status)
        try:
            key = new_key(system, me.name, me.name)
        except AccountError as exc:  # closed a moment ago
            raise HTTPException(403) from exc
        log.info("an agent key was made", extra={"user_id": me.id})
        return page(request, me, key=key)

    @router.post(f"{AGENT}/cancel", dependencies=posted)
    def cancel(request: Request, me: Me = Depends(signed_in)) -> Response:  # pyright: ignore[reportUnusedFunction]
        cancel_key(system, me.name, me.name)
        log.info("an agent key was cancelled", extra={"user_id": me.id})
        return page(request, me, notice="The key is cancelled. It opens nothing any more.")

    return router
