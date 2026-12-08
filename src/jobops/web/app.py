"""FastAPI application factory."""

from fastapi import FastAPI

from jobops import __version__


def create_app() -> FastAPI:
    """Build the JobOps web app."""
    app = FastAPI(title="JobOps", version=__version__)

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        """Liveness probe used by Docker and Compose health checks."""
        return {"status": "ok", "version": __version__}

    @app.get("/", tags=["ui"])
    def index() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        """Placeholder home route until the HTMX UI lands."""
        return {"app": "jobops", "message": "hello"}

    return app


app = create_app()
