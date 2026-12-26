"""What every answer of the app has, also one that no page made (JOB-105): security headers, and
error pages that say nothing about the inside."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from jobops.settings import get_settings
from jobops.web.guards import HEADERS

log = logging.getLogger(__name__)

#: The generated API pages load scripts from elsewhere. They exist only without a sign-in.
API_PAGES = ("/docs", "/redoc")
MORE = {
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=(), payment=()",
}
#: A year, as browsers ask for. Not for other names under the same domain: they are not ours.
HTTPS_ONLY = "max-age=31536000"

WORDS = {
    404: ("This page does not exist", "The address may be wrong, or what was here is gone."),
    405: ("This page does not exist", "The address may be wrong, or what was here is gone."),
    422: ("This did not work", "Something in the address or the form is not right."),
    429: ("Too many tries", "Wait 15 minutes, then try again."),
    500: ("Something went wrong", "It is not your fault. Try again in a minute."),
}


def security_headers() -> dict[str, str]:
    https = get_settings().jobops_app_url.startswith("https://")
    return HEADERS | MORE | ({"Strict-Transport-Security": HTTPS_ONLY} if https else {})


class SafeHeaders:
    """Adds the headers an answer does not have. What a page set itself stays."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(API_PAGES):
            await self.app(scope, receive, send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in security_headers().items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, with_headers)


def add_error_pages(app: FastAPI, templates: Jinja2Templates) -> None:
    """A page for someone in a browser, and JSON for everything else."""

    def answer(
        request: Request, status: int, detail: object, headers: dict[str, str] | None = None
    ) -> Response:
        # This runs outside SafeHeaders when the app has crashed
        headers = security_headers() | dict(headers or {})
        wants_page = "text/html" in request.headers.get("accept", "")
        if status < 400 or not wants_page or "HX-Request" in request.headers:
            return JSONResponse({"detail": detail}, status, headers)
        title, text = WORDS.get(status, ("This did not work", str(detail)))
        return templates.TemplateResponse(
            request, "error.html", {"title": title, "text": text}, status, headers
        )

    def refused(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)  # noqa: S101 - it is registered for this one
        return answer(request, exc.status_code, exc.detail, dict(exc.headers or {}))

    def invalid(request: Request, _: Exception) -> Response:
        # FastAPI's own answer repeats what was sent
        return answer(request, 422, WORDS[422][1])

    def crashed(request: Request, _: Exception) -> Response:
        return answer(request, 500, WORDS[500][0])  # the log has the rest

    app.add_exception_handler(HTTPException, refused)
    app.add_exception_handler(RequestValidationError, invalid)
    app.add_exception_handler(Exception, crashed)
