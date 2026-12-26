"""The pages for an account with a password: sign up, activate, sign in, reset (JOB-122).

Emails go out after the page has answered. The answer is the same whether or not an email is
sent, and so is the time it takes, so the pages do not tell who has an account.

A link opened from an email only shows a form. Mail programs open links to check them, so
nothing may happen before a person presses the button.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops import credentials, joining
from jobops.accounts import EMAIL
from jobops.credentials import ACTIVATE, RESET, TooManyTries
from jobops.outbox import Mail, send
from jobops.passwords import problem_with
from jobops.settings import get_settings
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.sign_in import ASKED, ask_for_code

log = logging.getLogger(__name__)

SIGN_UP = "/sign-up"
ACTIVATE_PAGE, RESET_PAGE = "/sign-in/activate", "/sign-in/reset"
MAX_BODY = 10_000

SENT = "Look in your inbox, and in spam."
WAIT = "Too many tries. Wait 15 minutes, then try again."
LINK_OVER = "This link was used already or is older than 30 minutes. Ask for a new one."


async def small_form(request: Request) -> dict[str, str]:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413, "this is too long")
    return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))


Values = Annotated[dict[str, str], Depends(small_form)]


def _switched_on() -> None:
    if not get_settings().password_sign_in_on:
        raise HTTPException(404)


def password_router(
    system: Engine,
    templates: Jinja2Templates,
    clock: Callable[[], datetime],
    post: Callable[[Mail], object] = send,
) -> APIRouter:
    router = APIRouter(tags=["sign-in"], dependencies=[Depends(local_only), Depends(_switched_on)])
    posted = [Depends(own_page_only)]

    def page(
        request: Request, name: str, status: int = 200, background: Mail | None = None, **more: str
    ) -> HTMLResponse:
        tasks = BackgroundTasks()
        if background is not None:
            tasks.add_task(post, background)
        return templates.TemplateResponse(
            request, name, more, status_code=status, headers=HEADERS, background=tasks
        )

    def message(request: Request, title: str, text: str, mail: Mail | None = None) -> HTMLResponse:
        return page(request, "message.html", background=mail, title=title, text=text)

    def new_password(form: dict[str, str], email: str) -> tuple[str, str]:
        """The password, and what is wrong with it or with typing it twice."""
        password = form.get("password", "")
        problem = problem_with(password, email)
        if not problem and password != form.get("again", ""):
            problem = "The two passwords are not the same."
        return password, problem

    def link_works(token: str, now: datetime) -> bool:
        return credentials.link_works(system, token, ACTIVATE, now) or joining.link_works(
            system, token, now
        )

    @router.get(SIGN_UP)
    def sign_up_form(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        return page(request, "sign_up.html")

    @router.post(SIGN_UP, dependencies=posted)
    def sign_up(request: Request, form: Values) -> Response:  # pyright: ignore[reportUnusedFunction]
        email = form.get("email", "").strip()
        password, problem = new_password(form, email)
        if not EMAIL.fullmatch(email):
            problem = "Enter your email address."
        if problem:
            return page(request, "sign_up.html", 400, problem=problem, email=email)
        link = get_settings().jobops_app_url + ACTIVATE_PAGE
        mail = joining.sign_up(system, email, password, link, clock())
        return message(
            request,
            "Check your email",
            f"An email with a link is on its way to {email}. {SENT}"
            if get_settings().jobops_open_sign_up
            else f"If {email} is invited, an email with an activation link is on its way. {SENT}",
            mail,
        )

    @router.get(ACTIVATE_PAGE)
    def activate_form(request: Request, token: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        if not link_works(token, clock()):
            return page(request, "sign_up.html", 400, problem=LINK_OVER)
        return page(request, "activate.html", token=token)

    @router.post(ACTIVATE_PAGE, dependencies=posted)
    def activate(request: Request, form: Values) -> Response:  # pyright: ignore[reportUnusedFunction]
        token, now = form.get("token", ""), clock()
        try:
            if joining.link_works(system, token, now):
                if joining.prove(system, token, form.get("password", ""), now):
                    log.info("someone asked to join")
                    return message(request, *ASKED)
                user_id = None
            else:
                user_id = credentials.activate(system, token, form.get("password", ""), now)
        except TooManyTries:
            return page(request, "activate.html", 429, problem=WAIT, token=token)
        if user_id is None:
            if not link_works(token, now):
                return page(request, "sign_up.html", 400, problem=LINK_OVER)
            problem = "This is not the password you chose when you signed up."
            return page(request, "activate.html", 400, problem=problem, token=token)
        log.info("account activated", extra={"user_id": user_id})
        return ask_for_code(system, user_id, now)

    @router.post("/sign-in/password", dependencies=posted)
    def sign_in(request: Request, form: Values) -> Response:  # pyright: ignore[reportUnusedFunction]
        email, now = form.get("email", "").strip(), clock()
        try:
            user_id = credentials.sign_in(system, email, form.get("password", ""), now)
        except TooManyTries:
            log.warning("sign-in refused: too many tries for one address")
            return page(request, "sign_in.html", 429, problem=WAIT, email=email)
        if user_id is None:
            log.warning("sign-in refused: wrong address or password")
            problem = "The email address or the password is wrong."
            return page(request, "sign_in.html", 400, problem=problem, email=email)
        return ask_for_code(system, user_id, now)

    @router.get("/sign-in/forgot")
    def forgot_form(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        return page(request, "forgot.html")

    @router.post("/sign-in/forgot", dependencies=posted)
    def forgot(request: Request, form: Values) -> Response:  # pyright: ignore[reportUnusedFunction]
        email, now = form.get("email", "").strip(), clock()
        if not EMAIL.fullmatch(email):
            return page(request, "forgot.html", 400, problem="Enter your email address.")
        link = get_settings().jobops_app_url + RESET_PAGE
        return message(
            request,
            "Check your email",
            f"If {email} has a JobOps password, an email with a link is on its way. {SENT}",
            credentials.forgot(system, email, link, now),
        )

    @router.get(RESET_PAGE)
    def reset_form(request: Request, token: str = "") -> Response:  # pyright: ignore[reportUnusedFunction]
        if not credentials.link_works(system, token, RESET, clock()):
            return page(request, "forgot.html", 400, problem=LINK_OVER)
        return page(request, "reset.html", token=token)

    @router.post(RESET_PAGE, dependencies=posted)
    def reset(request: Request, form: Values) -> Response:  # pyright: ignore[reportUnusedFunction]
        token, now = form.get("token", ""), clock()
        email = credentials.address_of(system, token, RESET, now)
        if email is None:
            return page(request, "forgot.html", 400, problem=LINK_OVER)
        password, problem = new_password(form, email)
        if problem:
            return page(request, "reset.html", 400, problem=problem, token=token)
        mail = credentials.reset(system, token, password, now)
        if mail is None:
            return page(request, "forgot.html", 400, problem=LINK_OVER)
        log.info("a password was changed")
        # No session yet: signing in also shows that the new password was saved
        return page(
            request,
            "sign_in.html",
            background=mail,
            notice="Your new password is saved. Sign in with it.",
            email=email,
        )

    return router
