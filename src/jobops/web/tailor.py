"""The "Tailor resume" button and the page with every tailored resume (JOB-79).

A click only saves a request; ``jobops.tailor_helper`` has the resume made. The button's part
of the page asks for its state every few seconds until the resume is there or has failed.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops.scoring.card import job_card
from jobops.scoring.ranking import ProfileChoice, list_profiles
from jobops.tailor_requests import (
    CannotTailor,
    Progress,
    open_requests,
    progress,
    request,
    saved_resumes,
)
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.tracker import day

VIEWS = ("row", "drawer", "card", "resumes")


@dataclass(frozen=True)
class Asked:
    """What the button needs to know of a job on the Resumes page."""

    posting_id: int
    title: str
    company: str
    closed: bool = False


def tailor_links(
    engine: Engine, profile: ProfileChoice, posting_ids: Sequence[int], now: datetime
) -> dict[str, object]:
    """What ``_tailor.html`` needs for these jobs."""

    def tailor_url(posting_id: int, view: str) -> str:
        return f"/jobs/{posting_id}/tailor?" + urlencode({"profile": profile.slug, "view": view})

    return {
        "profile": profile,
        "tailor": progress(engine, profile.id, posting_ids, now),
        "tailor_url": tailor_url,
    }


def tailor_router(
    engine: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])

    def find(request: Request) -> tuple[list[ProfileChoice], ProfileChoice | None]:
        profiles = list_profiles(engine)
        slug = request.query_params.get("profile") or (profiles[0].slug if profiles else "")
        return profiles, next((p for p in profiles if p.slug == slug), None)

    def find_job(request: Request, posting_id: str) -> tuple[ProfileChoice, int, str]:
        _, profile = find(request)
        known = posting_id.isascii() and posting_id.isdigit() and len(posting_id) <= 18
        view = request.query_params.get("view", "card")
        if profile is None or not known or view not in VIEWS:
            raise HTTPException(404)
        return profile, int(posting_id), view

    def part(
        http: Request, profile: ProfileChoice, key: int, view: str, problem: str | None = None
    ) -> Response:
        card = job_card(engine, profile.id, key)
        if card is None:
            raise HTTPException(404)
        context = tailor_links(engine, profile, [key], clock())
        if problem:
            context["tailor"] = {key: Progress("failed", problem)}
        return templates.TemplateResponse(
            http, "_tailor.html", {**context, "job": card.job, "view": view}, headers=HEADERS
        )

    @router.post("/jobs/{posting_id}/tailor", dependencies=[Depends(own_page_only)])
    def ask(http: Request, posting_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        profile, key, view = find_job(http, posting_id)
        if job_card(engine, profile.id, key) is None:
            raise HTTPException(404)
        problem = None
        try:
            request(engine, profile.id, key, clock())
        except CannotTailor as exc:
            problem = str(exc)
        if http.headers.get("HX-Request") != "true":  # no JavaScript
            if problem:
                raise HTTPException(409, problem)
            slug = urlencode({"profile": profile.slug})
            return RedirectResponse(f"/resumes?{slug}", 303, HEADERS)
        return part(http, profile, key, view, problem)

    @router.get("/jobs/{posting_id}/tailor")
    def state(http: Request, posting_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The button's part as it is now. Pages that show the resume itself load again when
        it is ready."""
        profile, key, view = find_job(http, posting_id)
        answer = part(http, profile, key, view)
        made = progress(engine, profile.id, [key], clock()).get(key)
        if view in ("card", "resumes") and (made is None or made.state == "done"):
            answer.headers["HX-Refresh"] = "true"
        return answer

    @router.get("/resumes", response_class=HTMLResponse)
    def resumes(http: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        profiles, profile = find(http)
        if profile is None:
            return templates.TemplateResponse(
                http,
                "no_profile.html",
                {"profiles": profiles, "profile": None},
                status_code=404 if profiles else 200,
                headers=HEADERS,
            )
        asked = [Asked(*row) for row in open_requests(engine, profile.id)]
        return templates.TemplateResponse(
            http,
            "resumes.html",
            {
                **tailor_links(engine, profile, [a.posting_id for a in asked], clock()),
                "profiles": profiles,
                "query": urlencode({"profile": profile.slug}),
                "requests": asked,
                "resumes": saved_resumes(engine, profile.id),
                "day": day,
            },
            headers=HEADERS,
        )

    return router
