"""The chat beside a tailored resume on the job's page (JOB-143).

A message is only saved; ``jobops.tailor_helper`` has it answered. While it is, the conversation
asks for itself again every two seconds. A change is saved when the person applies it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine
from starlette.background import BackgroundTask

from jobops.resume_chat import (
    LONGEST_MESSAGE,
    CannotChat,
    apply,
    ask,
    discard,
    messages,
)
from jobops.scoring.card import job_card
from jobops.scoring.prescore import score_stale
from jobops.scoring.ranking import ProfileChoice
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.visit import Visit, visits

log = logging.getLogger(__name__)


def chat_part(
    engine: Engine, profile: ProfileChoice, posting_id: int, now: datetime
) -> dict[str, object]:
    """What ``_chat.html`` needs."""

    def chat_url(turn: int | None = None, action: str = "") -> str:
        path = f"/jobs/{posting_id}/chat" + (f"/{turn}/{action}" if turn else "")
        return f"{path}?" + urlencode({"profile": profile.slug})

    return {
        "messages": messages(engine, profile.id, posting_id, now),
        "chat_url": chat_url,
        "longest_message": LONGEST_MESSAGE,
    }


def chat_router(
    system: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])
    visit = visits(system)

    def number(value: str) -> int:
        if not (value.isascii() and value.isdigit() and len(value) <= 18):
            raise HTTPException(404)
        return int(value)

    def find_job(me: Visit, posting_id: str) -> int:
        """The job, when this person can see it. Others do not exist for them."""
        job = number(posting_id)
        if job_card(me.engine, me.chosen.id, job) is None:
            raise HTTPException(404)
        return job

    def part(
        http: Request, me: Visit, job: int, problem: str = "", words: str = "", sent: bool = False
    ) -> Response:
        context = {
            **chat_part(me.engine, me.chosen, job, clock()),
            "chat_problem": problem,
            "chat_words": words,
            "new_form": sent or bool(problem),
        }
        return templates.TemplateResponse(http, "_chat_log.html", context, headers=HEADERS)

    def score_again(slug: str) -> None:
        try:
            score_stale(system, [slug], now=clock())
        except Exception:  # the facts are saved; the next run scores with them
            log.exception("the jobs could not be scored now")

    def back(me: Visit, job: int) -> Response:
        slug = urlencode({"profile": me.chosen.slug})
        return RedirectResponse(f"/jobs/{job}?{slug}#chat", 303, HEADERS)

    @router.get("/jobs/{posting_id}/chat")
    def conversation(http: Request, posting_id: str, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        job = find_job(me, posting_id)
        if not messages(me.engine, me.chosen.id, job, clock()):
            raise HTTPException(404)
        return part(http, me, job)

    @router.post("/jobs/{posting_id}/chat", dependencies=[Depends(own_page_only)])
    def send(  # pyright: ignore[reportUnusedFunction]
        http: Request,
        posting_id: str,
        words: Annotated[str, Form(max_length=20_000)] = "",
        me: Visit = Depends(visit),
    ) -> Response:
        job, problem = find_job(me, posting_id), ""
        try:
            ask(me.engine, me.chosen.id, job, words, clock())
        except CannotChat as exc:
            problem = str(exc)
        if http.headers.get("HX-Request") != "true":  # no JavaScript
            if problem:
                raise HTTPException(409, problem)
            return back(me, job)
        return part(http, me, job, problem, words if problem else "", sent=True)

    @router.post(
        "/jobs/{posting_id}/chat/{turn_id}/{choice}", dependencies=[Depends(own_page_only)]
    )
    def decide(  # pyright: ignore[reportUnusedFunction]
        http: Request, posting_id: str, turn_id: str, choice: str, me: Visit = Depends(visit)
    ) -> Response:
        job, turn, problem = find_job(me, posting_id), number(turn_id), ""
        learned = False
        try:
            if choice == "apply":
                learned = apply(me.engine, me.chosen.id, job, turn, clock())
            elif choice == "discard":
                discard(me.engine, me.chosen.id, job, turn)
            else:
                raise HTTPException(404)
        except CannotChat as exc:
            problem = str(exc)
        if http.headers.get("HX-Request") != "true":
            if problem:
                raise HTTPException(409, problem)
            answer = back(me, job)
        else:
            answer = part(http, me, job, problem)
        if learned:  # after the answer: it takes some seconds
            answer.background = BackgroundTask(score_again, me.chosen.slug)
        if choice == "apply" and not problem:  # the page shows the resume's length and tools
            answer.headers["HX-Refresh"] = "true"
        return answer

    return router
