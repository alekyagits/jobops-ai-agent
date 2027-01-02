"""App settings, read from the environment and an optional .env file."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from jobops.regions import Region, pick_regions

#: The app on this computer, where compose publishes it.
LOCAL_URL = "http://127.0.0.1:8000"
LOCAL_HOSTS = ("127.0.0.1", "localhost")
#: An MCP token: long enough that it cannot be guessed (``secrets.token_urlsafe(32)``).
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")
HOST_NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")

#: The time zone of the schedule and of the dates on the pages.
INDIA = ZoneInfo("Asia/Kolkata")


class Settings(BaseSettings):
    # A wrong setting stops the app; its error must not print the secrets among the others
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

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
    # Adzuna keyword search (JOB-25). Off unless switched on AND both keys are set: the
    # free key is 25 test calls in total, so nothing may spend them by accident.
    adzuna_app_id: str = ""
    adzuna_app_key: SecretStr = SecretStr("")
    jobops_adzuna_enabled: bool = False
    #: Call budget, counted from stored responses (defaults: Adzuna's API Access plan).
    jobops_adzuna_daily_calls: int = Field(default=500, ge=0)
    jobops_adzuna_monthly_calls: int = Field(default=5000, ge=0)
    #: Only ask for postings this many days old or newer.
    jobops_adzuna_max_days_old: int = Field(default=7, ge=1)
    #: Read the remote job boards Himalayas and We Work Remotely (JOB-165). Neither needs a key.
    jobops_remote_boards: bool = True
    #: Queue one catch-up run on worker start when a slot was missed (R1.2). Off only
    #: where the worker must not fetch, such as the CI image smoke test.
    jobops_catch_up: bool = True
    #: The clock the schedule and the dates on the pages follow, whatever the server's own
    #: time zone is (JOB-91). An IANA name, such as Asia/Kolkata.
    jobops_timezone: ZoneInfo = INDIA
    #: Closed postings and raw responses older than this are deleted (R10).
    jobops_retention_days: int = Field(default=14, ge=1)
    #: Raw responses only: kept this many days instead (JOB-90). They take most of the
    #: database and are only needed to replay a recent run. Unset: JOBOPS_RETENTION_DAYS.
    jobops_raw_retention_days: int | None = Field(default=None, ge=1)
    #: Private bucket for backups on S3-compatible storage (JOB-92). Set all four or none;
    #: empty keeps backups on this computer only.
    jobops_backup_endpoint: str = Field(default="", pattern=r"^(https?://[^/?#\s]+/?)?$")
    jobops_backup_bucket: str = ""
    jobops_backup_key_id: str = ""
    jobops_backup_secret_key: SecretStr = SecretStr("")
    #: "auto" for Cloudflare R2; the part after "s3." of the endpoint for Backblaze B2.
    jobops_backup_region: str = "auto"
    #: Backups of the last this many days that have one are kept, here and in the bucket.
    jobops_backup_keep_days: int = Field(default=14, ge=1)
    #: Public bucket for the totals of the runs, which a portfolio can show (JOB-153). Never the
    #: backup bucket. Set all four or none; empty publishes nothing.
    jobops_stats_endpoint: str = Field(default="", pattern=r"^(https?://[^/?#\s]+/?)?$")
    jobops_stats_bucket: str = ""
    jobops_stats_key_id: str = ""
    jobops_stats_secret_key: SecretStr = SecretStr("")
    jobops_stats_region: str = "auto"
    #: Separate mailbox for job emails, read over IMAP with TLS and never changed (JOB-117).
    #: Off unless switched on; the worker then also needs the host, the user and the password.
    jobops_mail_enabled: bool = False
    jobops_mail_host: str = ""
    jobops_mail_port: int = Field(default=993, ge=1, le=65535)
    jobops_mail_user: str = ""
    jobops_mail_password: SecretStr = SecretStr("")
    jobops_mail_folder: str = Field(default="INBOX", pattern=r"^[ !#-\[\]-~]{1,200}$")
    #: Private GitHub repository with the roles of the board check (JOB-150). Off unless switched
    #: on AND there is a token. The token only reads this one repository.
    jobops_inbox_enabled: bool = False
    jobops_inbox_repo: str = Field(default="", pattern=r"^([A-Za-z0-9-]+/[A-Za-z0-9._-]+)?$")
    jobops_inbox_token: SecretStr = SecretStr("")
    #: The profile the roles are for, by its id. A file for another one is rejected.
    jobops_inbox_profile: str = Field(
        default="usa",
        pattern=r"^ *[a-z0-9][a-z0-9-]*(=[a-z0-9][a-z0-9-]*)? *"
        r"(, *[a-z0-9][a-z0-9-]*(=[a-z0-9][a-z0-9-]*)? *)*$",
    )
    #: Open the links of jobs that no board checks once a day, and close those that are gone
    #: (JOB-166).
    jobops_link_check: bool = True
    #: Sign-in with Google (JOB-101): the id and secret of an OAuth client. Set both or none.
    #: Without them there is no sign-in, which is allowed only on this computer.
    jobops_google_client_id: str = Field(
        default="", pattern=r"^([A-Za-z0-9_-]+\.apps\.googleusercontent\.com)?$"
    )
    jobops_google_client_secret: SecretStr = SecretStr("")
    #: Sign-in with a password needs to send emails (JOB-122): an SMTP server with TLS from the
    #: start, such as smtp.gmail.com with an app password. Set all three or none.
    jobops_smtp_host: str = ""
    jobops_smtp_port: int = Field(default=465, ge=1, le=65535)
    jobops_smtp_user: str = Field(default="", pattern=r"^([^@\s<>]+@[^@\s<>]+)?$")
    jobops_smtp_password: SecretStr = SecretStr("")
    #: Anyone may ask for an account, and the admin accepts or refuses (JOB-128). Off: only
    #: people who were invited first can sign up.
    jobops_open_sign_up: bool = True
    #: Encrypts the authenticator secrets in the database (JOB-123). ``make secret-key``
    #: creates it; with another key, every user has to connect their app again.
    jobops_secret_key: SecretStr = SecretStr("")
    #: Whose data the mailbox, the tailor helper, ``make profiles`` and ``JOBOPS_MCP_TOKEN``
    #: use, and without a sign-in also the pages (JOB-100). The database starts with ``owner``.
    jobops_user: str = Field(default="owner", min_length=1, max_length=64)
    #: The one agent the MCP server answers, by the name it sends; "off" answers none (JOB-42).
    jobops_agent: str = Field(default="off", pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    #: Folder with one prompt file per role for role tailoring (JOB-73). Git-ignored.
    jobops_prompts_dir: Path = Path("prompts")
    #: Command that starts an agent for one "Tailor resume" click, as a JSON list (JOB-79).
    #: It gets its task on standard input; "{mcp}" becomes the path of an MCP config file.
    jobops_tailor_command: list[str] = []
    #: How many postings a scoring session takes when the user names no number (JOB-44).
    jobops_score_limit: int = Field(default=30, ge=1, le=100)
    #: Open postings older than this are kept, but not listed or scored by an agent (JOB-67).
    jobops_max_posting_age_days: int = Field(default=60, ge=1, le=3650)
    #: The countries this installation searches (JOB-107): names from ``jobops.regions``.
    #: Env example: JOBOPS_REGIONS=["india", "us"]
    jobops_regions: list[str] = Field(default_factory=lambda: ["india"])
    #: Only postings with a location in this list are stored (JOB-60). Labels as the
    #: location parser writes them. Unset, it is the places of the regions above. Env example:
    #: JOBOPS_TARGET_LOCATIONS=["Bengaluru, India", "Hyderabad, India", "Remote, India"]
    jobops_target_locations: list[str] | None = None
    #: Where people and agents reach the app, without a path: used in the links the MCP
    #: server answers with and by the tailor helper (JOB-88).
    jobops_app_url: str = Field(default=LOCAL_URL, pattern=r"^https?://[^/?#\s]+$")
    #: Host names the app answers to. A request for any other is refused, so a web page
    #: cannot reach the app through DNS rebinding (JOB-88).
    jobops_allowed_hosts: list[str] = Field(default_factory=lambda: list(LOCAL_HOSTS), min_length=1)
    #: Secret every MCP call must send as ``Authorization: Bearer <token>`` (JOB-89).
    #: ``make agent`` creates one. Empty turns the check off, which is allowed only while
    #: the app answers on this computer alone.
    jobops_mcp_token: SecretStr = SecretStr("")

    @field_validator("jobops_allowed_hosts")
    @classmethod
    def _plain_host_names(cls, hosts: list[str]) -> list[str]:
        for host in hosts:
            if not HOST_NAME.fullmatch(host):
                raise ValueError(f"{host!r} is not a host name: no scheme, port, path or '*'")
        return [host.lower() for host in hosts]

    @field_validator("jobops_raw_retention_days", "jobops_target_locations", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """compose passes an unset variable as an empty string."""
        return None if value == "" else value

    @field_validator("jobops_regions")
    @classmethod
    def _known_regions(cls, names: list[str]) -> list[str]:
        return [region.name for region in pick_regions(names)]

    @field_validator("jobops_mcp_token")
    @classmethod
    def _long_random_token(cls, token: SecretStr) -> SecretStr:
        value = token.get_secret_value()
        if value and not TOKEN.fullmatch(value):
            raise ValueError(
                "JOBOPS_MCP_TOKEN must be at least 32 letters, digits, '-' or '_'; "
                "make agent NAME=... creates one"
            )
        return token

    @field_validator("jobops_secret_key")
    @classmethod
    def _whole_secret_key(cls, key: SecretStr) -> SecretStr:
        value = key.get_secret_value()
        if value and not re.fullmatch(r"[A-Za-z0-9_-]{43}=", value):
            raise ValueError("JOBOPS_SECRET_KEY is not a key that make secret-key created")
        return key

    @model_validator(mode="after")
    def _token_off_only_here(self) -> Settings:
        others = sorted(set(self.jobops_allowed_hosts) - set(LOCAL_HOSTS))
        if others and not self.jobops_mcp_token.get_secret_value():
            raise ValueError(
                f"JOBOPS_MCP_TOKEN is empty while the app answers on {', '.join(others)}: "
                "anyone who reaches it could use the MCP server. Run make agent NAME=... "
                "to create a token"
            )
        return self

    @model_validator(mode="after")
    def _safe_sign_in(self) -> Settings:
        if bool(self.jobops_google_client_id) != bool(
            self.jobops_google_client_secret.get_secret_value()
        ):
            raise ValueError(
                "sign-in needs both JOBOPS_GOOGLE_CLIENT_ID and JOBOPS_GOOGLE_CLIENT_SECRET"
            )
        smtp = [
            self.jobops_smtp_host,
            self.jobops_smtp_user,
            self.jobops_smtp_password.get_secret_value(),
        ]
        if any(smtp) and not all(smtp):
            raise ValueError(
                "emails need JOBOPS_SMTP_HOST, JOBOPS_SMTP_USER and JOBOPS_SMTP_PASSWORD"
            )
        if self.sign_in_on and not self.jobops_mcp_token.get_secret_value():
            raise ValueError(
                "JOBOPS_MCP_TOKEN is empty while sign-in is on: any agent could read "
                "JOBOPS_USER's data. Run make agent NAME=... to create a token"
            )
        if self.sign_in_on and not self.jobops_secret_key.get_secret_value():
            raise ValueError(
                "JOBOPS_SECRET_KEY is empty while sign-in is on: it protects everyone's "
                "authenticator. Run make secret-key to create it"
            )
        others = sorted(set(self.jobops_allowed_hosts) - set(LOCAL_HOSTS))
        if others and not self.sign_in_on:
            raise ValueError(
                f"there is no sign-in while the app answers on {', '.join(others)}: anyone who "
                "reaches it would see your data. Set JOBOPS_GOOGLE_CLIENT_ID and "
                "JOBOPS_GOOGLE_CLIENT_SECRET, or JOBOPS_SMTP_* (docs/runbooks/sign-in.md)"
            )
        url = urlsplit(self.jobops_app_url)
        if url.scheme != "https" and url.hostname not in LOCAL_HOSTS:
            raise ValueError("JOBOPS_APP_URL must start with https:// off this computer")
        return self

    @model_validator(mode="after")
    def _whole_backup_bucket(self) -> Settings:
        values = {
            "JOBOPS_BACKUP_ENDPOINT": self.jobops_backup_endpoint,
            "JOBOPS_BACKUP_BUCKET": self.jobops_backup_bucket,
            "JOBOPS_BACKUP_KEY_ID": self.jobops_backup_key_id,
            "JOBOPS_BACKUP_SECRET_KEY": self.jobops_backup_secret_key.get_secret_value(),
        }
        missing = [name for name, value in values.items() if not value]
        if missing and len(missing) < len(values):
            raise ValueError(f"backups to a bucket also need {', '.join(missing)}")
        return self

    @model_validator(mode="after")
    def _whole_stats_bucket(self) -> Settings:
        values = {
            "JOBOPS_STATS_ENDPOINT": self.jobops_stats_endpoint,
            "JOBOPS_STATS_BUCKET": self.jobops_stats_bucket,
            "JOBOPS_STATS_KEY_ID": self.jobops_stats_key_id,
            "JOBOPS_STATS_SECRET_KEY": self.jobops_stats_secret_key.get_secret_value(),
        }
        missing = [name for name, value in values.items() if not value]
        if missing and len(missing) < len(values):
            raise ValueError(f"publishing the totals also needs {', '.join(missing)}")
        if self.jobops_stats_bucket and self.jobops_stats_bucket == self.jobops_backup_bucket:
            raise ValueError(
                "JOBOPS_STATS_BUCKET is the backup bucket: everyone can read the totals, so they "
                "need a bucket of their own"
            )
        return self

    @model_validator(mode="after")
    def _app_url_is_allowed(self) -> Settings:
        host = urlsplit(self.jobops_app_url).hostname
        if host not in self.jobops_allowed_hosts:
            raise ValueError(
                f"JOBOPS_APP_URL's host {host!r} is not in JOBOPS_ALLOWED_HOSTS, so the app "
                "would refuse its own address"
            )
        return self

    @property
    def inbox_profiles(self) -> dict[str, str]:
        """``usa,india=alekya`` as what the inbox calls a profile, and the profile it is here."""
        pairs = [part.strip().partition("=") for part in self.jobops_inbox_profile.split(",")]
        return {name: profile or name for name, _, profile in pairs}

    @property
    def inbox_on(self) -> bool:
        return (
            self.jobops_inbox_enabled
            and bool(self.jobops_inbox_repo)
            and bool(self.jobops_inbox_token.get_secret_value())
        )

    @property
    def google_sign_in_on(self) -> bool:
        return bool(self.jobops_google_client_id)

    @property
    def password_sign_in_on(self) -> bool:
        return bool(self.jobops_smtp_host)

    @property
    def sign_in_on(self) -> bool:
        return self.google_sign_in_on or self.password_sign_in_on

    @property
    def regions(self) -> tuple[Region, ...]:
        return pick_regions(self.jobops_regions)

    @property
    def target_locations(self) -> list[str]:
        """``JOBOPS_TARGET_LOCATIONS``, or else the places of the regions that are on."""
        if self.jobops_target_locations is not None:
            return self.jobops_target_locations
        return [place for region in self.regions for place in region.places]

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
