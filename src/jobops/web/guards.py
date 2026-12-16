"""What every page shares: response headers, and who may ask. There is no login."""

from __future__ import annotations

from fastapi import HTTPException, Request

LOCAL_HOSTS = ("127.0.0.1", "localhost")

HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "same-origin",
    "Vary": "HX-Request",
    "X-Content-Type-Options": "nosniff",
}


def local_only(request: Request) -> None:
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(421, "JobOps answers only on 127.0.0.1 and localhost")


def own_page_only(request: Request) -> None:
    """Refuse a click sent by another website: there is no login to protect the buttons."""
    site = request.headers.get("Sec-Fetch-Site")
    origin = request.headers.get("Origin")
    own = f"{request.url.scheme}://{request.url.netloc}"
    if site != "same-origin" if site is not None else origin != own:
        raise HTTPException(403, "only JobOps' own pages can do this")
