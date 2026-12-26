"""The page after the password or Google: connect an authenticator app, or type its code
(JOB-123, ADR 0014)."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime

import segno
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy import Engine

from jobops import second_step
from jobops.credentials import TooManyTries
from jobops.settings import get_settings
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.password import WAIT, Values
from jobops.web.sign_in import CODE, SIGN_IN, forget_pending, let_in, open_session, pending_of

log = logging.getLogger(__name__)

WRONG = "This code is wrong or was used already. Wait for the next one in the app."
OVER = "This took too long. Sign in again."
UNREADABLE = "Your authenticator cannot be checked. Ask the person who runs JobOps to reset it."


def code_problem(
    system: Engine, user_id: int, form: dict[str, str], now: datetime
) -> tuple[str, int]:
    """What is wrong with the code a signed-in user typed before something that matters, and
    the status of the answer. Empty when it is right."""
    try:
        right = second_step.confirm(system, user_id, form.get("code", ""), now)
    except TooManyTries:
        log.warning("a change was refused: too many codes")
        return WAIT, 429
    except second_step.Unreadable:
        return UNREADABLE, 500
    return ("", 200) if right else (WRONG, 400)


def second_step_router(
    system: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["sign-in"], dependencies=[Depends(local_only)])

    def page(request: Request, name: str, status: int = 200, **more: object) -> Response:
        return templates.TemplateResponse(request, name, more, status_code=status, headers=HEADERS)

    def over(request: Request) -> Response:
        response = page(request, "sign_in.html", 400, problem=OVER)
        forget_pending(response)
        return response

    def ask(request: Request, now: datetime, problem: str = "", status: int = 200) -> Response:
        """The QR code the first time, and after that only the box for a code."""
        found = second_step.look(system, pending_of(request), now)
        if found is None:
            return over(request)
        account, secret = found
        if not secret:
            return page(request, "code.html", status, problem=problem)
        picture = segno.make(second_step.app_link(secret, account), error="m", micro=False)
        return page(
            request,
            "connect.html",
            status,
            problem=problem,
            picture=Markup(picture.svg_inline(scale=5, light="#fff", dark="#000")),  # noqa: S704
            key=" ".join(re.findall("....", secret)),
        )

    @router.get(CODE)
    def code_page(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        if not get_settings().sign_in_on or not pending_of(request):
            return RedirectResponse(SIGN_IN, status_code=303, headers=HEADERS)
        try:
            return ask(request, clock())
        except second_step.Unreadable:
            return broken(request)

    @router.post(CODE, dependencies=[Depends(own_page_only)])
    def check(request: Request, form: Values) -> Response:  # pyright: ignore[reportUnusedFunction]
        token, code, now = pending_of(request), form.get("code", ""), clock()
        try:
            found = second_step.look(system, token, now)
            if found is None:
                return over(request)
            if found[1]:
                connected = second_step.connect(system, token, code, now)
                if connected is None:
                    return ask(request, now, WRONG, 400)
                user_id, codes = connected
                log.info("authenticator connected", extra={"user_id": user_id})
                response = page(request, "backup_codes.html", codes=codes)
                open_session(system, request, response, user_id, now)
                return response
            done = second_step.finish(system, token, code, now)
        except TooManyTries:
            log.warning("sign-in refused: too many codes for one user")
            return ask(request, now, WAIT, 429)
        except second_step.Unreadable:
            return broken(request)
        if done is None:
            log.warning("sign-in refused: wrong code")
            return ask(request, now, WRONG, 400)
        user_id, left = done
        if left is None:
            return let_in(system, request, user_id, now)
        log.warning("signed in with a backup code", extra={"user_id": user_id})
        response = page(request, "backup_used.html", left=left)
        open_session(system, request, response, user_id, now)
        return response

    def broken(request: Request) -> Response:
        log.error("an authenticator cannot be read: was JOBOPS_SECRET_KEY changed?")
        return page(request, "sign_in.html", 500, problem=UNREADABLE)

    return router
