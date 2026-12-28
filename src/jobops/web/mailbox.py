"""The Job mailbox page: each user connects the mailbox companies write to (JOB-147).

Connecting is tried with Google before anything is saved. The app password is never shown again,
also not in the form after a mistake. Disconnecting asks for nothing: it can only make things
safer.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter, Depends, Request, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine
from starlette.background import BackgroundTask

from jobops import own_mailbox
from jobops.credentials import TooManyTries
from jobops.settings import get_settings
from jobops.web.agent import Me, signed_in_user
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.password import WAIT, Values

log = logging.getLogger(__name__)

MAILBOX = "/mailbox"


def mailbox_router(
    system: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["mailbox"], dependencies=[Depends(local_only)])
    posted = [Depends(own_page_only)]
    signed_in = signed_in_user(system)

    def page(
        request: Request,
        me: Me,
        notice: str = "",
        problem: str = "",
        address: str = "",
        status: int = 200,
    ) -> Response:
        settings = get_settings()
        box = own_mailbox.connected(system, me.id)
        on_resume = own_mailbox.resume_address(system, me.id)
        return templates.TemplateResponse(
            request,
            "mailbox.html",
            {
                "box": box,
                "on_resume": on_resume,
                "zone": settings.jobops_timezone,
                "from_settings": me.name == settings.jobops_user,
                "notice": notice,
                "problem": problem,
                "address": address or (box.address if box else on_resume),
            },
            status_code=status,
            headers=HEADERS,
        )

    @router.get(MAILBOX)
    def show(request: Request, me: Me = Depends(signed_in)) -> Response:  # pyright: ignore[reportUnusedFunction]
        return page(request, me)

    @router.post(MAILBOX, dependencies=posted)
    def connect(request: Request, form: Values, me: Me = Depends(signed_in)) -> Response:  # pyright: ignore[reportUnusedFunction]
        address = form.get("address", "")
        try:
            own_mailbox.connect(system, me.id, address, form.get("password", ""), clock())
        except own_mailbox.NotConnected as exc:
            return page(request, me, problem=str(exc), address=address, status=400)
        except TooManyTries:
            return page(request, me, problem=WAIT, address=address, status=429)
        log.info("a mailbox was connected", extra={"user_id": me.id})
        answer = page(
            request,
            me,
            notice="Connected. Your emails of the last 30 days are being read now; look at the "
            "tracker in a minute.",
        )
        answer.background = BackgroundTask(own_mailbox.check_one, system, me.id)
        return answer

    @router.post(f"{MAILBOX}/disconnect", dependencies=posted)
    def disconnect(request: Request, me: Me = Depends(signed_in)) -> Response:  # pyright: ignore[reportUnusedFunction]
        if own_mailbox.disconnect(system, me.id):
            log.info("a mailbox was disconnected", extra={"user_id": me.id})
        return page(
            request,
            me,
            notice="Disconnected, and the app password is deleted here. Delete it in your Google "
            "account too.",
        )

    return router
