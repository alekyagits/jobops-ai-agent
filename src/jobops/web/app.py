"""FastAPI application factory."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from opentelemetry import trace
from starlette.responses import Response
from starlette.routing import Route

from jobops import __version__
from jobops.accounts import find_key
from jobops.db import make_engine
from jobops.ingest import report_last_success
from jobops.mcp_server import create_server, http_app, start_tool_errors
from jobops.scoring.backlog import report_backlog
from jobops.settings import get_settings
from jobops.source_health import report_source_health
from jobops.telemetry import configure_logging, setup_telemetry
from jobops.web.answers import SafeHeaders, add_error_pages
from jobops.web.jobs import HERE, STATIC_DIR, jobs_router
from jobops.web.sign_in import signed_in_only

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class FreshFiles(StaticFiles):
    """Styles and scripts that a browser may keep, but has to ask about each time. Otherwise it
    can show a page of the new version with the stylesheet of the old one. An unchanged file is
    answered with 304, without its content."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app() -> FastAPI:
    """Build the JobOps web app."""
    configure_logging()
    engine = make_engine()  # connects on first use
    settings = get_settings()
    mcp = create_server(
        engine, settings.jobops_agent, settings.jobops_score_limit, settings.jobops_app_url
    )
    mcp_app = http_app(
        mcp,
        settings.jobops_allowed_hosts,
        settings.jobops_mcp_token.get_secret_value(),
        lambda key: find_key(engine, key),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with mcp.session_manager.run():
            yield
        engine.dispose()

    app = FastAPI(
        title="JobOps",
        version=__version__,
        lifespan=lifespan,
        # The generated API pages are for developing on this computer, not for strangers
        openapi_url=None if settings.sign_in_on else "/openapi.json",
    )
    exporting = setup_telemetry(app)
    report_backlog(engine)
    report_last_success(engine)
    report_source_health(engine)
    start_tool_errors()
    log.info("app created", extra={"telemetry_export": exporting})

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        """Liveness probe used by Docker and Compose health checks."""
        return {"status": "ok", "version": __version__}

    @app.get("/hello", tags=["ui"], dependencies=[Depends(signed_in_only(engine))])
    def hello(name: str = "world") -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        """Hello route: shows a request span with a child span and a correlated log line."""
        with tracer.start_as_current_span("build_greeting") as span:
            span.set_attribute("greeting.name", name)
            message = f"hello, {name}"
            log.info("greeting built", extra={"greeting_name": name})
        return {"message": message}

    app.include_router(jobs_router(engine))
    app.mount("/static", FreshFiles(directory=STATIC_DIR), name="static")

    # A route and not a mount, so that an unknown address is a 404 of this app
    app.router.routes.append(Route("/mcp", mcp_app))
    add_error_pages(app, Jinja2Templates(directory=HERE / "templates"))
    app.add_middleware(SafeHeaders)
    return app


app = create_app()
