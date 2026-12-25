"""The first pages of a new user: country and places, then a resume (JOB-103)."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Callable
from datetime import datetime
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from jobops import onboarding
from jobops.onboarding import WORK_MODES, ChoiceError
from jobops.resume_text import LARGEST_FILE, ResumeError, read_resume
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.visit import Visit, visits

log = logging.getLogger(__name__)

START, RESUME = "/start", "/start/resume"
SMALL = 10_000
TOO_LARGE = "This file is larger than 5 MB."


class _InMemory(MultiPartParser):
    """Never writes the upload to a temporary file."""

    spool_max_size = LARGEST_FILE + SMALL


async def _limited(request: Request, limit: int) -> AsyncGenerator[bytes]:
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
            raise HTTPException(413, TOO_LARGE)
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

    def newcomer(me: Visit = Depends(visit)) -> Visit:
        """These pages are for someone without a profile; others go to their jobs."""
        if me.profiles:
            raise HTTPException(303, "you have a profile", headers=HEADERS | {"Location": "/"})
        return me

    def go(address: str) -> RedirectResponse:
        return RedirectResponse(address, status_code=303, headers=HEADERS)

    def page(request: Request, name: str, status: int = 200, **more: object) -> HTMLResponse:
        return templates.TemplateResponse(
            request, name, {"profiles": [], **more}, status_code=status, headers=HEADERS
        )

    def places_page(
        request: Request, region: str, places: set[str], modes: set[str], problem: str = ""
    ) -> HTMLResponse:
        return page(
            request,
            "start_places.html",
            400 if problem else 200,
            choices=onboarding.choices(),
            region=region,
            places=places,
            modes=modes,
            work_modes=WORK_MODES,
            problem=problem,
        )

    @router.get(START)
    def places_form(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        saved = onboarding.find(me.engine)
        if saved is None:
            only = onboarding.choices()
            first = only[0].region.name if len(only) == 1 else ""
            return places_page(request, first, set(), set(WORK_MODES))
        places = {str(place["city"]) for place in saved.locations}
        modes = {str(mode) for place in saved.locations for mode in place["work_modes"]}
        return places_page(request, saved.region, places, modes)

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
            return places_page(request, region, places, modes, str(exc))
        await run_in_threadpool(
            onboarding.save_places, me.engine, me.user_id, region, found, clock()
        )
        return go(RESUME)

    def resume_page(request: Request, me: Visit, problem: str = "", status: int = 200) -> Response:
        saved = onboarding.find(me.engine)
        if saved is None:
            return go(START)
        return page(request, "start_resume.html", status, saved=saved, problem=problem)

    @router.get(RESUME)
    def resume_form(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        return resume_page(request, me)

    @router.post(RESUME, dependencies=posted)
    async def upload(request: Request, me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        if await run_in_threadpool(onboarding.find, me.engine) is None:
            return go(START)
        try:
            text = await run_in_threadpool(read_resume, await _uploaded(request))
        except ResumeError as exc:
            log.info("a resume was not accepted", extra={"user_id": me.user_id})
            return await run_in_threadpool(resume_page, request, me, str(exc), 400)
        except HTTPException:
            return await run_in_threadpool(resume_page, request, me, TOO_LARGE, 413)
        await run_in_threadpool(onboarding.save_resume, me.engine, me.user_id, text, clock())
        log.info("a resume was uploaded", extra={"user_id": me.user_id, "characters": len(text)})
        return go(RESUME)

    @router.post("/start/forget", dependencies=posted)
    def forget(me: Visit = Depends(newcomer)) -> Response:  # pyright: ignore[reportUnusedFunction]
        onboarding.forget(me.engine, me.user_id)
        log.info("the answers of a new user were deleted", extra={"user_id": me.user_id})
        return go("/")

    return router
