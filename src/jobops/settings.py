"""App settings, read from the environment and an optional .env file."""

from __future__ import annotations

from functools import lru_cache
from urllib.parse import quote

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
