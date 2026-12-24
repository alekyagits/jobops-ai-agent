"""The tracker at ``/tracker`` (R8.2, JOB-50): jobs by stage, with counts and history.

Every stage button redraws the whole tracker, since a move changes two stages' counts. So do
the answers to a company's email (JOB-120).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops.mail_meaning import Kind
from jobops.mail_suggestions import accept, choose, ignore, overview
from jobops.scoring.ranking import ProfileChoice, list_profiles
from jobops.settings import get_settings
from jobops.tracker import MOVES, Stage, furthest, move, tracked_jobs
from jobops.web.guards import HEADERS, local_only, own_page_only

#: The order of the sections: what needs attention first, finished ones last.
SECTIONS: tuple[Stage, ...] = (
    "offer",
    "interviewing",
    "applied",
    "saved",
    "rejected",
    "withdrawn",
)

#: The answer to a click from an old tab.
STALE = "Nothing changed: this email was answered or its job moved in the meantime."
#: How a kind of email is called on the page.
MAIL_KINDS: dict[Kind, str] = {
    "received": "Application received",
    "interview": "Interview",
    "assessment": "Test or assignment",
    "rejection": "Rejection",
    "offer": "Offer",
    "unclear": "Unclear",
}


def day(when: datetime) -> str:
    """``16 Dec 2026``, as the calendar shows it in ``JOBOPS_TIMEZONE``."""
    local = when.astimezone(get_settings().jobops_timezone)
    return f"{local.day} {local:%b %Y}"


def is_back(before: Stage, after: Stage) -> bool:
    """Whether a move corrects or reopens, rather than being a next step."""
    order = list(MOVES)
    return order.index(after) < order.index(before)


def number(text: str) -> int:
    """An id from an address; 404 for anything else."""
    if not (text.isascii() and text.isdigit() and len(text) <= 18):
        raise HTTPException(404)
    return int(text)


def tracker_router(
    engine: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])

    def find_profile(request: Request) -> tuple[list[ProfileChoice], ProfileChoice | None]:
        profiles = list_profiles(engine)
        slug = request.query_params.get("profile") or (profiles[0].slug if profiles else "")
        return profiles, next((p for p in profiles if p.slug == slug), None)

    def page(
        request: Request,
        profiles: list[ProfileChoice],
        profile: ProfileChoice,
        notice: str | None = None,
        partial: bool = False,
        open_unmatched: bool = False,
    ) -> HTMLResponse:
        jobs = tracked_jobs(engine, profile.id)
        return templates.TemplateResponse(
            request,
            "_tracker.html" if partial else "tracker.html",
            {
                "profiles": profiles,
                "profile": profile,
                "query": urlencode({"profile": profile.slug}),
                "counts": {stage: sum(j.stage == stage for j in jobs) for stage in MOVES},
                "reached": {s: furthest(jobs, s) for s in ("applied", "interviewing", "offer")},
                "sections": [(s, [j for j in jobs if j.stage == s]) for s in SECTIONS],
                "moves": MOVES,
                "is_back": is_back,
                "day": day,
                "notice": notice,
                "mail": overview(engine, profile.id, clock()),
                "mail_kinds": MAIL_KINDS,
                "open_unmatched": open_unmatched,
            },
            headers=HEADERS,
        )

    def answer(
        request: Request,
        profiles: list[ProfileChoice],
        profile: ProfileChoice,
        notice: str,
        open_unmatched: bool = False,
    ) -> Response:
        if request.headers.get("HX-Request") != "true":  # no JavaScript: load the page again
            return RedirectResponse(
                f"/tracker?{urlencode({'profile': profile.slug})}", 303, HEADERS
            )
        return page(request, profiles, profile, notice, True, open_unmatched)

    @router.get("/tracker", response_class=HTMLResponse)
    def tracker(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        profiles, profile = find_profile(request)
        if profile is None:
            return templates.TemplateResponse(
                request,
                "no_profile.html",
                {"profiles": profiles, "profile": None},
                status_code=404 if profiles else 200,
                headers=HEADERS,
            )
        return page(request, profiles, profile)

    @router.post("/tracker/{posting_id}/{stage}", dependencies=[Depends(own_page_only)])
    def change(request: Request, posting_id: str, stage: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Move a job. From an old tab the move may no longer fit: then nothing changes, and
        the answer shows the tracker as it is now."""
        profiles, profile = find_profile(request)
        if profile is None or stage not in MOVES:
            raise HTTPException(404)
        key = number(posting_id)
        job = next((j for j in tracked_jobs(engine, profile.id) if j.posting_id == key), None)
        if job is None:
            raise HTTPException(404)
        moved = move(engine, profile.id, key, stage, clock())
        notice = (
            f"Moved to {stage}: {job.title}, {job.company}."
            if moved
            else "Nothing was moved: this job changed in the meantime."
        )
        return answer(request, profiles, profile, notice)

    @router.post(
        "/tracker/email/{email_id}/accept/{posting_id}/{stage}",
        dependencies=[Depends(own_page_only)],
    )
    def accept_email(  # pyright: ignore[reportUnusedFunction]
        request: Request, email_id: str, posting_id: str, stage: str
    ) -> Response:
        profiles, profile = find_profile(request)
        if profile is None or stage not in MOVES:
            raise HTTPException(404)
        done = accept(engine, profile.id, number(email_id), number(posting_id), stage, clock())
        return answer(request, profiles, profile, f"Moved to {stage}." if done else STALE)

    @router.post(
        "/tracker/email/{email_id}/job/{posting_id}", dependencies=[Depends(own_page_only)]
    )
    def choose_job(request: Request, email_id: str, posting_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        profiles, profile = find_profile(request)
        if profile is None:
            raise HTTPException(404)
        done = choose(engine, profile.id, number(email_id), number(posting_id))
        return answer(request, profiles, profile, "Job chosen." if done else STALE)

    @router.post("/tracker/email/{email_id}/ignore", dependencies=[Depends(own_page_only)])
    def ignore_email(request: Request, email_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        profiles, profile = find_profile(request)
        if profile is None:
            raise HTTPException(404)
        key, now = number(email_id), clock()
        listed = any(m.id == key for m in overview(engine, profile.id, now).unmatched)
        done = ignore(engine, profile.id, key, now)
        notice = "Email ignored." if done else STALE
        return answer(request, profiles, profile, notice, open_unmatched=listed)

    return router
