"""FastAPI application factory."""

import logging

from fastapi import FastAPI
from opentelemetry import trace

from jobops import __version__
from jobops.telemetry import configure_logging, setup_telemetry

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


def create_app() -> FastAPI:
    """Build the JobOps web app."""
    configure_logging()
    app = FastAPI(title="JobOps", version=__version__)
    exporting = setup_telemetry(app)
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

    return app


app = create_app()
