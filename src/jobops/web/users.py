"""The Users page: accounts, requests to join and the record of changes (JOB-128, ADR 0017).

For admins only; everybody else gets the same answer as for a page that does not exist. It
works with ``admin_engine``, which cannot read what people keep in JobOps. The code from the
admin's own authenticator is asked again before access is removed or an authenticator reset,
so an open browser is not enough for that.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.background import BackgroundTasks
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops import accounts, joining, second_step
from jobops.accounts import AccountError
from jobops.credentials import TooManyTries
from jobops.outbox import Mail, send
from jobops.settings import get_settings
from jobops.users import admin_engine
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.password import WAIT, Values
from jobops.web.second_step import UNREADABLE, WRONG
from jobops.web.sign_in import SIGN_IN, ask_to_sign_in, session_of

log = logging.getLogger(__name__)

USERS = "/users"


@dataclass(frozen=True)
class Admin:
    id: int
    name: str
    engine: Engine  # for accounts only


def waiting_for(system: Engine, user_id: int) -> int | None:
    """How many requests wait for this user's answer; None for someone who is no admin."""
    if not accounts.is_admin(system, user_id):
        return None
    return len(joining.waiting(admin_engine(system)))


def users_router(
    system: Engine,
    templates: Jinja2Templates,
    clock: Callable[[], datetime],
    post: Callable[[Mail], object] = send,
) -> APIRouter:
    router = APIRouter(tags=["users"], dependencies=[Depends(local_only)])
    posted = [Depends(own_page_only)]

    def admin(request: Request) -> Admin:
        if not get_settings().sign_in_on:
            raise HTTPException(404)
        session = session_of(system, request)
        if session is None:
            raise ask_to_sign_in(request)
        user_id, name = session
        if not accounts.is_admin(system, user_id):
            raise HTTPException(404)
        request.state.signed_in = name
        return Admin(user_id, name, admin_engine(system))

    def page(
        request: Request,
        me: Admin,
        notice: str = "",
        problem: str = "",
        status: int = 200,
        mail: Mail | None = None,
    ) -> Response:
        now = clock()
        waiting = joining.waiting(me.engine)
        request.state.waiting = len(waiting)
        tasks = BackgroundTasks()
        if mail is not None and get_settings().password_sign_in_on:
            tasks.add_task(post, mail)
        return templates.TemplateResponse(
            request,
            "users.html",
            {
                "me": me.name,
                "accounts": accounts.accounts(me.engine, now),
                "waiting": waiting,
                "events": accounts.events(me.engine),
                "open_sign_up": get_settings().jobops_open_sign_up,
                "notice": notice,
                "problem": problem,
            },
            status_code=status,
            headers=HEADERS,
            background=tasks,
        )

    def wrong(request: Request, me: Admin, exc: AccountError) -> Response:
        text = str(exc)
        return page(request, me, problem=text[:1].upper() + text[1:], status=400)

    def code_problem(me: Admin, form: dict[str, str]) -> tuple[str, int]:
        """What is wrong with the admin's code, and the status of the answer."""
        try:
            right = second_step.confirm(system, me.id, form.get("code", ""), clock())
        except TooManyTries:
            log.warning("a change to an account was refused: too many codes")
            return WAIT, 429
        except second_step.Unreadable:
            return UNREADABLE, 500
        return ("", 200) if right else (WRONG, 400)

    def sign_in_page() -> str:
        return get_settings().jobops_app_url + SIGN_IN

    @router.get(USERS)
    def users(request: Request, me: Admin = Depends(admin)) -> Response:  # pyright: ignore[reportUnusedFunction]
        return page(request, me)

    @router.post(f"{USERS}/invite", dependencies=posted)
    def invite(request: Request, form: Values, me: Admin = Depends(admin)) -> Response:  # pyright: ignore[reportUnusedFunction]
        name, email = form.get("name", "").strip(), form.get("email", "").strip().lower()
        try:
            accounts.invite(me.engine, name, email, me.name)
        except AccountError as exc:
            return wrong(request, me, exc)
        mail = Mail(
            email,
            "You are invited to JobOps",
            f"You can use JobOps now. Sign up with this address:\n\n{sign_in_page()}\n",
        )
        return page(request, me, f"{email} is invited as {name}.", mail=mail)

    @router.post(f"{USERS}/requests/{{request_id}}/accept", dependencies=posted)
    def accept(  # pyright: ignore[reportUnusedFunction]
        request: Request, request_id: int, form: Values, me: Admin = Depends(admin)
    ) -> Response:
        try:
            done = joining.accept(
                me.engine, request_id, form.get("name", "").strip(), me.name, clock()
            )
        except AccountError as exc:
            return wrong(request, me, exc)
        log.info("a request to join was accepted")
        mail = Mail(
            done.email,
            "Your JobOps account is ready",
            f"Your request was accepted. Sign in here:\n\n{sign_in_page()}\n",
        )
        back = ", with everything they had" if done.is_back else ""
        return page(request, me, f"{done.name} can sign in now{back}.", mail=mail)

    @router.post(f"{USERS}/requests/{{request_id}}/refuse", dependencies=posted)
    def refuse(request: Request, request_id: int, me: Admin = Depends(admin)) -> Response:  # pyright: ignore[reportUnusedFunction]
        try:
            joining.refuse(me.engine, request_id, me.name, clock())
        except AccountError as exc:
            return wrong(request, me, exc)
        return page(request, me, "The request is refused. No email was sent.")

    @router.post(f"{USERS}/{{name}}/sign-out", dependencies=posted)
    def sign_out(request: Request, name: str, me: Admin = Depends(admin)) -> Response:  # pyright: ignore[reportUnusedFunction]
        try:
            ended = accounts.sign_out(me.engine, name, me.name)
        except AccountError as exc:
            return wrong(request, me, exc)
        if name == me.name:
            return RedirectResponse(SIGN_IN, status_code=303, headers=HEADERS)
        return page(request, me, f"{name} is signed out of {ended} browser(s).")

    @router.post(f"{USERS}/{{name}}/new-phone", dependencies=posted)
    def new_phone(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, form: Values, me: Admin = Depends(admin)
    ) -> Response:
        problem, status = code_problem(me, form)
        if problem:
            return page(request, me, problem=problem, status=status)
        try:
            accounts.reset_authenticator(me.engine, name, me.name)
        except AccountError as exc:
            return wrong(request, me, exc)
        if name == me.name:
            return RedirectResponse(SIGN_IN, status_code=303, headers=HEADERS)
        return page(request, me, f"{name} connects a new authenticator at the next sign-in.")

    @router.post(f"{USERS}/{{name}}/remove", dependencies=posted)
    def remove(  # pyright: ignore[reportUnusedFunction]
        request: Request, name: str, form: Values, me: Admin = Depends(admin)
    ) -> Response:
        problem, status = code_problem(me, form)
        if problem:
            return page(request, me, problem=problem, status=status)
        try:
            accounts.uninvite(me.engine, name, me.name, clock())
        except AccountError as exc:
            return wrong(request, me, exc)
        log.warning("access was removed from an account")
        return page(request, me, f"{name} has no access any more. Their data stays for 60 days.")

    return router
