"""The first pages of a new user: country and places (JOB-103), a resume, and checking what
JobOps read from it (JOB-126). Later, the same pages change a profile made here."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Callable
from datetime import datetime
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from jobops import alike, details, onboarding
from jobops.db.models import Onboarding
from jobops.details import NotReady
from jobops.onboarding import WORK_MODES, ChoiceError
from jobops.postings.area import own_regions
from jobops.resume_reading import Draft, families
from jobops.resume_text import LARGEST_FILE, ResumeError, read_resume
from jobops.scoring.prescore import score_stale
from jobops.scoring.ranking import ProfileChoice
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.visit import Visit, visits

log = logging.getLogger(__name__)

START, RESUME, CHECK = "/start", "/start/resume", "/start/check"
SMALL = 10_000
LONG_FORM = 500_000


class _InMemory(MultiPartParser):
    """Never writes the upload to a temporary file."""

    spool_max_size = LARGEST_FILE + SMALL


async def _limited(
    request: Request, limit: int, problem: str = "This file is larger than 5 MB."
) -> AsyncGenerator[bytes]:
    size = 0
    chunks = request.stream()
    async for chunk in chunks:
        size += len(chunk)
        if size > limit:
            # A browser shows the answer only after it sent everything: let a file that is a
            # few times too large pass by, without keeping it
            async for rest in chunks:
                size += len(rest)
                if size > 10 * limit:
                    break
            raise HTTPException(413, problem)
        yield chunk


async def _uploaded(request: Request) -> bytes:
    """The one file of the form. Read only now, after the person is known."""
    try:
        parser = _InMemory(
            request.headers,
            _limited(request, LARGEST_FILE + SMALL),
            max_files=1,
            max_fields=1,
        )
        form = await parser.parse()
    except (MultiPartException, KeyError) as exc:
        raise ResumeError("Choose a file first.") from exc
    try:
        file = form.get("resume")
        return await file.read() if isinstance(file, UploadFile) else b""
    finally:
        await form.close()


def start_router(
    system: Engine, templates: Jinja2Templates, clock: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])
    visit = visits(system)
    posted = [Depends(own_page_only)]

    def mine(me: Visit) -> ProfileChoice | None:
        return next((p for p in me.profiles if p.editable), None)

    def newcomer(me: Visit = Depends(visit)) -> Visit:
        """These pages are for someone without a profile, or with one to change here. Of
        several profiles from files, each is changed in its file."""
        if me.profiles and mine(me) is None:
            raise HTTPException(303, "you have a profile", headers=HEADERS | {"Location": "/"})
        return me

    def to_check(saved: Onboarding) -> bool:
        return bool(saved.resume_text) or saved.draft is not None

    def go(address: str) -> RedirectResponse:
        return RedirectResponse(address, status_code=303, headers=HEADERS)

    def page(
        request: Request, me: Visit, name: str, status: int = 200, **more: object
    ) -> HTMLResponse:
        values = {"profiles": me.profiles, "profile": mine(me), **more}
        return templates.TemplateResponse(
            request, name, values, status_code=status, headers=HEADERS
        )

    def places_page(
        request: Request,
        me: Visit,
        region: str,
        places: set[str],
        modes: set[str],
        problem: str = "",
        reached: int = 1,
    ) -> HTMLResponse:
        return page(
            request,
            me,
            "start_places.html",
            400 if problem else 200,
            choices=onboarding.choices(),
            region=region,
            places=places,
            modes=modes,
            work_modes=WORK_MODES,
            problem=problem,
            reached=reached,
        )

    @router.get(START)
    def places_form(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        saved = details.begun(me.engine, me.user_id)
        if saved is None:
            only = onboarding.choices()
            first = only[0].region.name if len(only) == 1 else ""
            return places_page(request, me, first, set(), set(WORK_MODES))
        places = {str(place["city"]) for place in saved.locations}
        modes = {str(mode) for place in saved.locations for mode in place["work_modes"]}
        reached = 3 if to_check(saved) else 2
        return places_page(request, me, saved.region, places, modes, reached=reached)

    @router.post(START, dependencies=posted)
    async def save_places(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        body = b"".join([chunk async for chunk in _limited(request, SMALL)])
        form = parse_qs(body.decode("utf-8", "replace"))
        region = form.get("region", [""])[0]
        # Each country has its own list, so a place of another country does not count
        places, modes = set(form.get(f"place-{region}", [])), set(form.get("mode", []))
        try:
            found = onboarding.locations(region, places, modes)
        except ChoiceError as exc:
            return places_page(request, me, region, places, modes, str(exc))
        await run_in_threadpool(
            onboarding.save_places, me.engine, me.user_id, region, found, clock()
        )
        saved = await run_in_threadpool(details.begun, me.engine, me.user_id)
        return go(CHECK if saved and to_check(saved) else RESUME)

    def resume_page(request: Request, me: Visit, problem: str = "", status: int = 200) -> Response:
        saved = details.begun(me.engine, me.user_id)
        if saved is None:
            return go(START)
        reached = 3 if to_check(saved) else 2
        return page(
            request, me, "start_resume.html", status, saved=saved, problem=problem, reached=reached
        )

    @router.get(RESUME)
    def resume_form(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        return resume_page(request, me)

    @router.post(RESUME, dependencies=posted)
    async def upload(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        saved = await run_in_threadpool(details.begun, me.engine, me.user_id)
        if saved is None:
            return go(START)
        try:
            text = await run_in_threadpool(read_resume, await _uploaded(request))
        except ResumeError as exc:
            log.info("a resume was not accepted", extra={"user_id": me.user_id})
            return await run_in_threadpool(resume_page, request, me, str(exc), 400)
        except HTTPException as exc:
            return await run_in_threadpool(resume_page, request, me, str(exc.detail), 413)
        await run_in_threadpool(onboarding.save_resume, me.engine, saved, text, clock())
        log.info("a resume was uploaded", extra={"user_id": me.user_id, "characters": len(text)})
        return go(f"{CHECK}?uploaded=1")

    @router.post("/start/forget", dependencies=posted)
    def forget(me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        if me.profiles:  # the answers belong to the profile now
            return go(CHECK)
        onboarding.forget(me.engine, me.user_id)
        log.info("the answers of a new user were deleted", extra={"user_id": me.user_id})
        return go("/")

    def check_page(
        request: Request,
        me: Visit,
        draft: Draft,
        saved: Onboarding,
        problems: dict[str, str] | None = None,
        kept: list[str] | None = None,
    ) -> HTMLResponse:
        asked = set(request.query_params) if request.method == "GET" else set[str]()
        return page(
            request,
            me,
            "start_check.html",
            400 if problems else 200,
            draft=draft,
            in_the_us="us" in own_regions(saved.locations),
            from_resume=bool(saved.resume_text),
            problems=problems or {},
            families=families(),
            saved_now="saved" in asked,
            uploaded="uploaded" in asked and bool(saved.resume_text),
            kept=kept or [],
            pairs=alike.pairs(draft),
            waiting=details.waiting(me.engine, saved),
            reached=3,
        )

    @router.get(CHECK)
    def check_form(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        saved = details.begun(me.engine, me.user_id)
        if saved is None or not to_check(saved):
            return go(START if saved is None else RESUME)
        draft, kept = details.draft_of(me.engine, saved, clock().date())
        return check_page(request, me, draft, saved, kept=kept)

    @router.post(CHECK, dependencies=posted)
    async def check(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        body = b"".join(
            [chunk async for chunk in _limited(request, LONG_FORM, "This is too long.")]
        )
        form = parse_qs(body.decode("utf-8", "replace"), max_num_fields=2000)
        return await run_in_threadpool(checked, request, me, form)

    def checked(request: Request, me: Visit, form: dict[str, list[str]]) -> Response:
        saved = details.begun(me.engine, me.user_id)
        if saved is None or not to_check(saved):
            return go(START if saved is None else RESUME)
        draft, now = details.from_form(form), clock()
        choices = [form[name][0] for name in form if name.startswith("same-")]
        alike.choose(draft, choices, (saved.draft or {}).get("both", []))
        what = form.get("do", ["save"])[0]
        verb, _, target = what.partition("-")
        block, _, number = target.partition("-")
        place = f"{CHECK}?saved=1"
        if verb == "add" and block in details.BLOCKS:
            place = f"{CHECK}#{block}-{details.add_block(draft, block)}"
        elif verb == "remove" and block in details.BLOCKS and number.isdecimal():
            draft[block] = [row for n, row in enumerate(draft[block]) if n != int(number)]
            place = CHECK
        details.save_draft(me.engine, saved, draft, now)
        if what != "confirm":
            return go(place)
        try:
            slug = details.confirm(me.engine, me.user_id, draft, now)
        except NotReady as exc:
            return check_page(request, me, draft, saved, exc.problems)
        log.info("the details of a profile were confirmed", extra={"user_id": me.user_id})
        try:
            score_stale(system, [slug], now=now)
        except Exception:  # the profile is there; the next run scores for it
            log.exception("the jobs could not be scored now", extra={"user_id": me.user_id})
        return go("/?" + urlencode({"profile": slug, "confirmed": 1}))

    return router
