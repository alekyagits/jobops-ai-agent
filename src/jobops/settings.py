"""App settings, read from the environment and an optional .env file."""

from __future__ import annotations

from functools import lru_cache
from urllib.parse import quote

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Full URL wins when set (compose sets it); otherwise built from the POSTGRES_* parts
    # so `make migrate` and tests work against the compose database from the host.
    database_url: str | None = None
    postgres_user: str = "jobops"
    postgres_password: str = ""
    postgres_db: str = "jobops"
    postgres_host: str = "127.0.0.1"
    postgres_host_port: int = 5433

    # Polite collection (R2.4). Requests per second per source; sources not listed use
    # their adapter's default. Env example: JOBOPS_SOURCE_RATE_LIMITS={"greenhouse": 2}
    jobops_user_agent: str = "jobops/0.1 (+https://example.com/contact)"
    jobops_source_rate_limits: dict[str, float] = {}
    jobops_http_max_attempts: int = 4
    jobops_http_timeout_s: float = 20.0
    #: Queue one catch-up run on worker start when a slot was missed (R1.2). Off only
    #: where the worker must not fetch, such as the CI image smoke test.
    jobops_catch_up: bool = True
    #: Closed postings and raw responses older than this are deleted (R10).
    jobops_retention_days: int = Field(default=14, ge=1)
    #: Only postings with a location in this list are stored (JOB-60). Labels as the
    #: location parser writes them. Env example:
    #: JOBOPS_TARGET_LOCATIONS=["Bengaluru, India", "Hyderabad, India", "Remote, India"]
    jobops_target_locations: list[str] = Field(
        default_factory=lambda: ["Bengaluru, India", "Hyderabad, India", "Remote, India"]
    )

    def sqlalchemy_url(self) -> str:
        """Database URL with the psycopg 3 driver, which SQLAlchemy needs spelled out."""
        if self.database_url:
            return to_psycopg_url(self.database_url)
        user = quote(self.postgres_user, safe="")
        password = quote(self.postgres_password, safe="")
        return (
            f"postgresql+psycopg://{user}:{password}"
            f"@{self.postgres_host}:{self.postgres_host_port}/{self.postgres_db}"
        )


def to_psycopg_url(url: str) -> str:
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    raise ValueError("DATABASE_URL must be a postgresql:// URL")


@lru_cache
def get_settings() -> Settings:
    return Settings()
