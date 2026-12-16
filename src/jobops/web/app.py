"""FastAPI application factory."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from opentelemetry import trace

from jobops import __version__
from jobops.db import make_engine
from jobops.mcp_server import create_server, http_app
from jobops.scoring.backlog import report_backlog
from jobops.settings import get_settings
from jobops.telemetry import configure_logging, setup_telemetry

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


def create_app() -> FastAPI:
    """Build the JobOps web app."""
    configure_logging()
    engine = make_engine()  # connects on first use
    settings = get_settings()
    mcp = create_server(engine, settings.jobops_agent, settings.jobops_score_limit)
    mcp_app = http_app(mcp)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with mcp.session_manager.run():
            yield
        engine.dispose()

    app = FastAPI(title="JobOps", version=__version__, lifespan=lifespan)
    exporting = setup_telemetry(app)
    report_backlog(engine)
    log.info("app created", extra={"telemetry_export": exporting})

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        """Liveness probe used by Docker and Compose health checks."""
        return {"status": "ok", "version": __version__}

    @app.get("/", tags=["ui"])
    def index() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        """Placeholder home route until the HTMX UI lands."""
        return {"app": "jobops", "message": "hello"}

    @app.get("/hello", tags=["ui"])
    def hello(name: str = "world") -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        """Hello route: shows a request span with a child span and a correlated log line."""
        with tracer.start_as_current_span("build_greeting") as span:
            span.set_attribute("greeting.name", name)
            message = f"hello, {name}"
            log.info("greeting built", extra={"greeting_name": name})
        return {"message": message}

    # Last, because it takes every path not matched above; it only serves /mcp.
    app.mount("/", mcp_app)
    return app


app = create_app()
