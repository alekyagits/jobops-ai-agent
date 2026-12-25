"""The "Add a job" page at ``/add`` (R7, JOB-48): paste a job, or read it from a link.

Reading a link only fills in the form; nothing is stored until the person adds the job.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops.manual import LIMITS, JobForm, LinkError, add_job, read_link
from jobops.settings import get_settings
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.visit import Visit, visits

#: Room for the longest description, with every character sent as %XX%XX%XX.
MAX_BODY = 1_000_000


async def form_values(request: Request) -> dict[str, str]:
    """The fields of a posted form, refusing one that is too large."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413, "this is too long for a job description")
    return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))


FormValues = Annotated[dict[str, str], Depends(form_values)]


def add_router(
    system: Engine,
    templates: Jinja2Templates,
    clock: Callable[[], datetime],
    reader: Callable[[str], Awaitable[JobForm]] = read_link,
) -> APIRouter:
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])
    visit = visits(system)

    def page(
        request: Request,
        me: Visit,
        form: JobForm,
        errors: dict[str, str] | None = None,
        notice: str | None = None,
        status: int = 200,
    ) -> HTMLResponse:
        profile = me.profile or (me.profiles[0] if me.profiles else None)
        return templates.TemplateResponse(
            request,
            "add.html" if profile else "no_profile.html",
            {
                "profiles": me.profiles,
                "profile": profile,
                "form": form,
                "errors": errors or {},
                "notice": notice,
                "limits": LIMITS,
                "today": clock().astimezone(get_settings().jobops_timezone).date().isoformat(),
            },
            status_code=status,
            headers=HEADERS,
        )

    @router.get("/add", response_class=HTMLResponse)
    def empty_form(request: Request, me: Visit = Depends(visit)) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        return page(request, me, JobForm())

    @router.post("/add/read", dependencies=[Depends(own_page_only)])
    def read(request: Request, values: FormValues, me: Visit = Depends(visit)) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """Fill in the form from its link. What was typed stays when the link fails."""
        typed = JobForm.from_values(values)

        async def fetch() -> JobForm:
            return await reader(typed.url)

        try:
            found = asyncio.run(fetch())  # this handler runs in a worker thread
        except LinkError as exc:
            return page(request, me, typed, {"url": str(exc)}, status=422)
        return page(request, me, found, notice="Check the details below, then add the job.")

    @router.post("/add", dependencies=[Depends(own_page_only)])
    def add(request: Request, values: FormValues, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        form, now = JobForm.from_values(values), clock()
        errors = form.problems(now.astimezone(get_settings().jobops_timezone).date())
        if errors:
            return page(request, me, form, errors, status=422)
        posting_id = add_job(system, form, now, me.user_id)
        if me.profile is None:  # nobody to show it to
            return RedirectResponse("/", 303, HEADERS)
        slug = request.query_params.get("profile")
        query = f"?{urlencode({'profile': slug})}" if slug else ""
        return RedirectResponse(f"/jobs/{posting_id}{query}", 303, HEADERS)

    return router
