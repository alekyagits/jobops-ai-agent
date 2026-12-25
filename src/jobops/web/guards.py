"""What every page shares: response headers, and where a request may come from."""

from __future__ import annotations

from fastapi import HTTPException, Request

from jobops.settings import get_settings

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
    """Refuse a host name the app was not set up for (JOBOPS_ALLOWED_HOSTS)."""
    hosts = get_settings().jobops_allowed_hosts
    if request.url.hostname not in hosts:
        raise HTTPException(421, f"JobOps answers only on {', '.join(hosts)}")


def own_page_only(request: Request) -> None:
    """Refuse a click sent by another website: the browser would add the person's cookie."""
    site = request.headers.get("Sec-Fetch-Site")
    origin = request.headers.get("Origin")
    own = f"{request.url.scheme}://{request.url.netloc}"
    if site != "same-origin" if site is not None else origin != own:
        raise HTTPException(403, "only JobOps' own pages can do this")
