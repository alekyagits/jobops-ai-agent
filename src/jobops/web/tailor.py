"""The "Tailor resume" button and the page with every tailored resume (JOB-79).

A click only saves a request; ``jobops.tailor_helper`` has the resume made. The button's part
of the page asks for its state every few seconds until the resume is there or has failed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops.scoring.card import job_card
from jobops.scoring.ranking import ProfileChoice
from jobops.settings import get_settings
from jobops.tailor_requests import (
    CannotTailor,
    Progress,
    lengths,
    open_requests,
    progress,
    request,
    saved_resumes,
)
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.tracker import day
from jobops.web.visit import Visit, visits

VIEWS = ("row", "drawer", "card", "resumes")


@dataclass(frozen=True)
class Asked:
    """What the button needs to know of a job on the Resumes page."""

    posting_id: int
    title: str
    company: str
    region: str | None = None  # the country that was chosen
    closed: bool = False


def clicked_region(params: Mapping[str, str]) -> str | None:
    """The country button the person clicked; ``None`` when the address names none."""
    region = params.get("region")
    return region if region in {r.name for r in get_settings().regions} else None


def tailor_links(
    engine: Engine,
    profile: ProfileChoice,
    posting_ids: Sequence[int],
    now: datetime,
    region: str | None = None,
) -> dict[str, object]:
    """What ``_tailor.html`` needs for these jobs. The resume gets the format of ``region``,
    the country the person is looking at; a job can bring its own."""

    def tailor_url(posting_id: int, view: str, own: str | None = None) -> str:
        chosen = own or region
        query = {"profile": profile.slug, "view": view} | ({"region": chosen} if chosen else {})
        return f"/jobs/{posting_id}/tailor?" + urlencode(query)

    return {
        "profile": profile,
        "tailor": progress(engine, profile.id, posting_ids, now),
        "tailor_url": tailor_url,
        "tailor_pages": lengths(engine, profile.id, posting_ids),
    }


def tailor_router(
    system: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])

    visit = visits(system)

    def find_job(request: Request, me: Visit, posting_id: str) -> tuple[ProfileChoice, int, str]:
        known = posting_id.isascii() and posting_id.isdigit() and len(posting_id) <= 18
        view = request.query_params.get("view", "card")
        if not known or view not in VIEWS:
            raise HTTPException(404)
        return me.chosen, int(posting_id), view

    def part(
        http: Request,
        me: Visit,
        profile: ProfileChoice,
        key: int,
        view: str,
        problem: str | None = None,
    ) -> Response:
        card = job_card(me.engine, profile.id, key)
        if card is None:
            raise HTTPException(404)
        region = clicked_region(http.query_params)
        context = tailor_links(me.engine, profile, [key], clock(), region)
        if problem:
            context["tailor"] = {key: Progress("failed", problem)}
        return templates.TemplateResponse(
            http, "_tailor.html", {**context, "job": card.job, "view": view}, headers=HEADERS
        )

    @router.post("/jobs/{posting_id}/tailor", dependencies=[Depends(own_page_only)])
    def ask(  # pyright: ignore[reportUnusedFunction]
        http: Request,
        posting_id: str,
        pages: Annotated[str, Form(max_length=10)] = "",
        me: Visit = Depends(visit),
    ) -> Response:
        profile, key, view = find_job(http, me, posting_id)
        if job_card(me.engine, profile.id, key) is None:
            raise HTTPException(404)
        problem = None
        try:
            length = int(pages) if pages in ("1", "2") else None
            region = clicked_region(http.query_params)
            request(me.engine, profile.id, key, clock(), region, length)
        except CannotTailor as exc:
            problem = str(exc)
        if http.headers.get("HX-Request") != "true":  # no JavaScript
            if problem:
                raise HTTPException(409, problem)
            slug = urlencode({"profile": profile.slug})
            return RedirectResponse(f"/resumes?{slug}", 303, HEADERS)
        return part(http, me, profile, key, view, problem)

    @router.get("/jobs/{posting_id}/tailor")
    def state(http: Request, posting_id: str, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The button's part as it is now. Pages that show the resume itself load again when
        it is ready."""
        profile, key, view = find_job(http, me, posting_id)
        answer = part(http, me, profile, key, view)
        made = progress(me.engine, profile.id, [key], clock()).get(key)
        if view in ("card", "resumes") and (made is None or made.state == "done"):
            answer.headers["HX-Refresh"] = "true"
        return answer

    @router.get("/resumes", response_class=HTMLResponse)
    def resumes(http: Request, me: Visit = Depends(visit)) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        profiles, profile = me.profiles, me.profile
        if profile is None:
            return templates.TemplateResponse(
                http,
                "no_profile.html",
                {"profiles": profiles, "profile": None},
                status_code=404 if profiles else 200,
                headers=HEADERS,
            )
        asked = [Asked(*row) for row in open_requests(me.engine, profile.id)]
        return templates.TemplateResponse(
            http,
            "resumes.html",
            {
                **tailor_links(me.engine, profile, [a.posting_id for a in asked], clock()),
                "profiles": profiles,
                "query": urlencode({"profile": profile.slug}),
                "requests": asked,
                "resumes": saved_resumes(me.engine, profile.id),
                "day": day,
            },
            headers=HEADERS,
        )

    return router
