"""The tracker at ``/tracker`` (R8.2, JOB-50): a list with a tab per stage and the jobs to follow up
first (JOB-139), or a board with a column per stage, and a weekly goal (JOB-137).

Every stage button redraws the whole tracker, since a move changes two stages' counts. So do
the answers to a company's email (JOB-120).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from datetime import datetime
from functools import partial as partial_of
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops.inbox import fits
from jobops.mail_meaning import Kind
from jobops.mail_suggestions import accept, choose, ignore, overview
from jobops.settings import get_settings
from jobops.tracker import (
    FOLLOW_UP_DAYS,
    MAX_GOAL,
    MOVES,
    STEPS,
    Stage,
    TrackedJob,
    days_since,
    follow_up,
    furthest,
    move,
    needs_follow_up,
    sent_since,
    set_weekly_goal,
    tracked_jobs,
    week_start,
    weekly_goal,
)
from jobops.web.companies import company_tone
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.sources import source_text
from jobops.web.visit import Visit, visits

#: The columns of the board, and what an empty one says.
COLUMNS: dict[Stage, str] = {
    "saved": "Jobs you save in the list wait here.",
    "applied": "Move a job here when you have applied.",
    "interviewing": "Interviews show up here.",
    "offer": "Good things land here.",
}
#: Below the board: where the way ended.
ENDED: dict[Stage, str] = {"rejected": "None, and that is fine.", "withdrawn": "None."}

#: The tabs of the list, and the stages in each.
TABS: dict[str, tuple[Stage, ...]] = {
    "all": tuple(MOVES),
    "applied": ("applied",),
    "interviewing": ("interviewing",),
    "offer": ("offer",),
    "saved": ("saved",),
    "closed": ("rejected", "withdrawn"),
}
#: The orders of the list.
ORDERS = {"latest": "Latest change", "oldest": "Longest waiting", "company": "Company"}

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


def days(count: int) -> str:
    return {0: "today", 1: "1 day"}.get(count, f"{count} days")


@dataclass(frozen=True)
class Look:
    """How the person looks at the tracker. It is in the address, and every button keeps it."""

    view: str = "list"
    tab: str = "all"
    order: str = "latest"

    def query(self, slug: str, **changed: str) -> str:
        look = replace(self, **changed)
        given = {f.name: getattr(look, f.name) for f in fields(Look)}
        plain = {f.name: f.default for f in fields(Look)}
        kept = {name: value for name, value in given.items() if value != plain[name]}
        return urlencode({"profile": slug, **kept})


def look_of(request: Request) -> Look:
    """From the address. What it does not know is as if it were not there."""
    asked = request.query_params
    return Look(
        view="board" if asked.get("view") == "board" else "list",
        tab=asked["tab"] if asked.get("tab") in TABS else "all",
        order=asked["order"] if asked.get("order") in ORDERS else "latest",
    )


def next_step(stage: Stage) -> Stage | None:
    """The usual next stage, which has a button of its own on the card."""
    to = MOVES[stage][0]
    return to if to in STEPS and not is_back(stage, to) else None


def number(text: str) -> int:
    """An id from an address; 404 for anything else."""
    if not (text.isascii() and text.isdigit() and len(text) <= 18):
        raise HTTPException(404)
    return int(text)


def tracker_router(
    system: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])

    visit = visits(system)

    def page(
        request: Request,
        me: Visit,
        notice: str | None = None,
        partial: bool = False,
        open_unmatched: bool = False,
    ) -> HTMLResponse:
        profile = me.chosen
        jobs = tracked_jobs(me.engine, profile.id)
        now, zone, look = clock(), get_settings().jobops_timezone, look_of(request)
        mail = overview(me.engine, profile.id, now)
        due: set[int] = set()
        for job in jobs:
            heard = [
                m.received_at for m in mail.by_job.get(job.posting_id, ()) if m.kind != "received"
            ]
            if needs_follow_up(job, now, zone, max(heard, default=None)):
                due.add(job.posting_id)
        listed = [j for j in jobs if j.stage in TABS[look.tab]]  # the latest change first
        if look.order == "oldest":
            listed.reverse()
        elif look.order == "company":
            listed.sort(key=lambda j: j.company.casefold())

        def ago(when: datetime) -> str:
            return days(days_since(when, now, zone))

        return templates.TemplateResponse(
            request,
            "_tracker.html" if partial else "tracker.html",
            {
                "profiles": me.profiles,
                "profile": profile,
                "query": urlencode({"profile": profile.slug}),  # for links to other pages
                "here": look.query(profile.slug),  # for buttons: the answer looks the same
                "look": look,
                "look_at": partial_of(look.query, profile.slug),
                "tabs": {tab: sum(j.stage in of for j in jobs) for tab, of in TABS.items()},
                "orders": ORDERS,
                "due": due,
                "fits": fits(me.engine, profile.id),
                "groups": [
                    ("due", [j for j in listed if j.posting_id in due]),
                    ("rest", [j for j in listed if j.posting_id not in due]),
                ],
                "follow_up_days": FOLLOW_UP_DAYS,
                "ago": ago,
                "counts": {stage: sum(j.stage == stage for j in jobs) for stage in MOVES},
                "reached": {s: furthest(jobs, s) for s in ("applied", "interviewing", "offer")},
                "columns": [
                    (s, says, [j for j in jobs if j.stage == s]) for s, says in COLUMNS.items()
                ],
                "ended": [
                    (s, says, [j for j in jobs if j.stage == s]) for s, says in ENDED.items()
                ],
                "goal": weekly_goal(me.engine, profile.id),
                "max_goal": MAX_GOAL,
                "this_week": sent_since(jobs, week_start(now, zone)),
                "moves": MOVES,
                "is_back": is_back,
                "company_tone": company_tone,
                "source_text": source_text,
                "next_step": next_step,
                "day": day,
                "notice": notice,
                "mail": mail,
                "mail_kinds": MAIL_KINDS,
                "open_unmatched": open_unmatched,
            },
            headers=HEADERS,
        )

    def answer(
        request: Request,
        me: Visit,
        notice: str,
        open_unmatched: bool = False,
    ) -> Response:
        if request.headers.get("HX-Request") != "true":  # no JavaScript: load the page again
            return RedirectResponse(
                f"/tracker?{look_of(request).query(me.chosen.slug)}", 303, HEADERS
            )
        return page(request, me, notice, True, open_unmatched)

    @router.get("/tracker", response_class=HTMLResponse)
    def tracker(request: Request, me: Visit = Depends(visit)) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        if me.profile is None:
            return templates.TemplateResponse(
                request,
                "no_profile.html",
                {"profiles": me.profiles, "profile": None},
                status_code=404 if me.profiles else 200,
                headers=HEADERS,
            )
        return page(request, me)

    @router.post("/tracker/goal", dependencies=[Depends(own_page_only)])
    def goal(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        goal: Annotated[str, Form()] = "",
        remove: Annotated[str, Form()] = "",
        me: Visit = Depends(visit),
    ) -> Response:
        """Set the weekly goal, or remove it."""
        profile = me.chosen
        if remove:
            set_weekly_goal(me.engine, profile.id, None)
            return answer(request, me, "Weekly goal removed.")
        text = goal.strip()
        if not (text.isascii() and text.isdigit() and 1 <= int(text[:9]) <= MAX_GOAL):
            raise HTTPException(422, f"a weekly goal is a number from 1 to {MAX_GOAL}")
        set_weekly_goal(me.engine, profile.id, int(text[:9]))
        return answer(request, me, f"Weekly goal set to {int(text[:9])}.")

    def tracked(me: Visit, posting_id: str) -> TrackedJob:
        key = number(posting_id)
        for job in tracked_jobs(me.engine, me.chosen.id):
            if job.posting_id == key:
                return job
        raise HTTPException(404)

    @router.post("/tracker/{posting_id}/followed-up", dependencies=[Depends(own_page_only)])
    def followed_up(request: Request, posting_id: str, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The person asked the company: the reminder comes back later."""
        job = tracked(me, posting_id)
        if follow_up(me.engine, me.chosen.id, job.posting_id, clock()):
            again = f"The reminder is back in {FOLLOW_UP_DAYS} days."
            return answer(request, me, f"Followed up: {job.title}, {job.company}. {again}")
        return answer(request, me, "Nothing changed: this job is not waiting for an answer.")

    @router.post("/tracker/{posting_id}/{stage}", dependencies=[Depends(own_page_only)])
    def change(
        request: Request, posting_id: str, stage: str, me: Visit = Depends(visit)
    ) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Move a job. From an old tab the move may no longer fit: then nothing changes, and
        the answer shows the tracker as it is now."""
        profile = me.chosen
        if stage not in MOVES:
            raise HTTPException(404)
        job = tracked(me, posting_id)
        moved = move(me.engine, profile.id, job.posting_id, stage, clock())
        notice = (
            f"Moved to {stage}: {job.title}, {job.company}."
            if moved
            else "Nothing was moved: this job changed in the meantime."
        )
        return answer(request, me, notice)

    @router.post(
        "/tracker/email/{email_id}/accept/{posting_id}/{stage}",
        dependencies=[Depends(own_page_only)],
    )
    def accept_email(  # pyright: ignore[reportUnusedFunction]
        request: Request, email_id: str, posting_id: str, stage: str, me: Visit = Depends(visit)
    ) -> Response:
        profile = me.chosen
        if stage not in MOVES:
            raise HTTPException(404)
        done = accept(me.engine, profile.id, number(email_id), number(posting_id), stage, clock())
        return answer(request, me, f"Moved to {stage}." if done else STALE)

    @router.post(
        "/tracker/email/{email_id}/job/{posting_id}", dependencies=[Depends(own_page_only)]
    )
    def choose_job(
        request: Request, email_id: str, posting_id: str, me: Visit = Depends(visit)
    ) -> Response:  # pyright: ignore[reportUnusedFunction]
        profile = me.chosen
        done = choose(me.engine, profile.id, number(email_id), number(posting_id))
        return answer(request, me, "Job chosen." if done else STALE)

    @router.post("/tracker/email/{email_id}/ignore", dependencies=[Depends(own_page_only)])
    def ignore_email(request: Request, email_id: str, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        profile = me.chosen
        key, now = number(email_id), clock()
        listed = any(m.id == key for m in overview(me.engine, profile.id, now).unmatched)
        done = ignore(me.engine, profile.id, key, now)
        notice = "Email ignored." if done else STALE
        return answer(request, me, notice, open_unmatched=listed)

    return router
