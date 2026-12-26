"""The sign-in page, the way to Google and back, and signing out (JOB-101, ADR 0012).

The session cookie cannot be read by scripts, is not sent with another website's requests
other than a plain link, and over HTTPS is tied to this exact host (``__Host-``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx2 as httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from jobops import joining
from jobops.accounts import LONGEST, end_session, find_invited, find_session, start_session
from jobops.second_step import PENDING_LASTS, begin
from jobops.settings import LOCAL_HOSTS, get_settings
from jobops.web.google import Attempt, Client, SignInFailed, finish, start
from jobops.web.guards import HEADERS, local_only, own_page_only

log = logging.getLogger(__name__)

SIGN_IN = "/sign-in"
CALLBACK = "/sign-in/google/callback"
#: The second step, after the password or Google
CODE = "/sign-in/code"
#: What someone without an account sees once their address is proven
ASKED = (
    "Your request is sent",
    "Your address is confirmed. The admin of JobOps has to accept your request before you can "
    "sign in. You get an email then.",
)
#: The time to pick an account and type a password at Google
ATTEMPT_LASTS = 600


def _cookie(name: str) -> str:
    """Browsers accept ``__Host-`` only over HTTPS; on this computer there is none."""
    return f"__Host-{name}" if _https() else name


def _https() -> bool:
    return get_settings().jobops_app_url.startswith("https://")


def _set_cookie(response: Response, name: str, value: str, seconds: int) -> None:
    # Lax: with Strict, the browser would not send it when coming back from Google
    response.set_cookie(
        _cookie(name),
        value,
        max_age=seconds,
        path="/",
        secure=_https(),
        httponly=True,
        samesite="lax",
    )


def session_of(system: Engine, request: Request) -> tuple[int, str] | None:
    """The id and name of the user whose browser this is, or None."""
    return find_session(system, request.cookies.get(_cookie("session"), ""), datetime.now(UTC))


def ask_to_sign_in(request: Request) -> HTTPException:
    """What a request without a session gets: a page goes to sign-in, and so does the page
    around a button or a part that loads later."""
    background = request.headers.get("Sec-Fetch-Mode", "navigate") != "navigate"
    if "HX-Request" in request.headers or background:
        return HTTPException(401, "sign in first", headers=HEADERS | {"HX-Redirect": SIGN_IN})
    return HTTPException(303, "sign in first", headers=HEADERS | {"Location": SIGN_IN})


def ask_for_code(system: Engine, user_id: int, now: datetime) -> Response:
    """After the right password or Google account: go on to the second step."""
    response = RedirectResponse(CODE, status_code=303, headers=HEADERS)
    token = begin(system, user_id, now)
    _set_cookie(response, "pending", token, int(PENDING_LASTS.total_seconds()))
    return response


def pending_of(request: Request) -> str:
    return request.cookies.get(_cookie("pending"), "")


def forget_pending(response: Response) -> None:
    _set_cookie(response, "pending", "", 0)


def open_session(
    system: Engine, request: Request, response: Response, user_id: int, now: datetime
) -> None:
    """Sign the browser in with this response. Only after both steps."""
    log.info("signed in", extra={"user_id": user_id})
    token = start_session(system, user_id, now, request.cookies.get(_cookie("session"), ""))
    _set_cookie(response, "session", token, int(LONGEST.total_seconds()))
    forget_pending(response)


def let_in(system: Engine, request: Request, user_id: int, now: datetime) -> Response:
    """Sign in after both steps, and go to the job list."""
    response = RedirectResponse("/", status_code=303, headers=HEADERS)
    open_session(system, request, response, user_id, now)
    return response


def signed_in_only(system: Engine) -> Callable[[Request], None]:
    """For a page that shows nobody's data, but is not for strangers either."""

    def check(request: Request) -> None:
        if get_settings().sign_in_on and session_of(system, request) is None:
            raise ask_to_sign_in(request)

    return check


def sign_in_router(
    system: Engine,
    templates: Jinja2Templates,
    clock: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
) -> APIRouter:
    router = APIRouter(tags=["sign-in"], dependencies=[Depends(local_only)])

    def client() -> Client:
        s = get_settings()
        return Client(
            s.jobops_google_client_id,
            s.jobops_google_client_secret.get_secret_value(),
            s.jobops_app_url + CALLBACK,
        )

    def go(address: str) -> RedirectResponse:
        return RedirectResponse(address, status_code=303, headers=HEADERS)

    def page(request: Request, problem: str = "", status: int = 200) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "sign_in.html", {"problem": problem}, status_code=status, headers=HEADERS
        )

    @router.get(SIGN_IN)
    def sign_in(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        if not get_settings().sign_in_on or session_of(system, request) is not None:
            return go("/")
        return page(request)

    @router.get("/sign-in/google")
    def to_google(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        settings = get_settings()
        if not settings.google_sign_in_on:
            return go("/")
        # Google comes back to JOBOPS_APP_URL. A cookie set for localhost is not sent to
        # 127.0.0.1, so begin there too.
        home = urlsplit(settings.jobops_app_url).hostname
        if home in LOCAL_HOSTS and request.url.hostname != home:
            return go(settings.jobops_app_url + "/sign-in/google")
        attempt = Attempt.new()
        response = go(start(client(), attempt))
        _set_cookie(response, "attempt", attempt.cookie, ATTEMPT_LASTS)
        return response

    @router.get(CALLBACK)
    def from_google(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        if not get_settings().google_sign_in_on:
            return go("/")
        attempt = Attempt.from_cookie(request.cookies.get(_cookie("attempt"), ""))
        now = clock()
        try:
            account = finish(client(), attempt, request.query_params, now, transport)
        except SignInFailed as exc:
            log.warning("sign-in failed: %s", exc)
            response = page(request, str(exc), 400)
        else:
            user_id = find_invited(system, account)
            if user_id is None and joining.ask_with_google(system, account, now):
                log.info("someone asked to join")
                title, text = ASKED
                response = templates.TemplateResponse(
                    request, "message.html", {"title": title, "text": text}, headers=HEADERS
                )
            elif user_id is None:
                log.warning("sign-in refused: this Google account is not invited")
                response = page(
                    request, "This Google account is not invited. Try another one.", 403
                )
            else:
                response = ask_for_code(system, user_id, now)
        _set_cookie(response, "attempt", "", 0)  # each attempt works once
        return response

    @router.post("/sign-out", dependencies=[Depends(own_page_only)])
    def sign_out(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        end_session(system, request.cookies.get(_cookie("session"), ""))
        response = go(SIGN_IN)
        _set_cookie(response, "session", "", 0)
        return response

    return router
