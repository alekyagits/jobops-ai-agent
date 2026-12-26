"""What must hold before JobOps is reachable from the internet (JOB-105)."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from jobops import limits
from jobops.db import make_engine
from jobops.limits import SIGN_IN_TRIES, SIGN_IN_WITHIN, Limiter, client_of
from jobops.settings import get_settings
from jobops.web.app import create_app
from test_password_sign_in import HOME, OWN, TOKEN, Site
from test_password_sign_in import site as site  # the fixture

ROOT = Path(__file__).parents[1]
PAGE = {"Accept": "text/html"}
#: What someone without a session may open. Anything new here needs a good reason.
PUBLIC = {
    "/healthz",
    "/sign-in",
    "/sign-in/activate",
    "/sign-in/code",
    "/sign-in/forgot",
    "/sign-in/google",
    "/sign-in/google/callback",
    "/sign-in/password",
    "/sign-in/reset",
    "/sign-out",
    "/sign-up",
}


@pytest.fixture
def app(site: Site, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """The whole app with sign-in on, as on a server."""
    monkeypatch.setattr("jobops.web.app.make_engine", lambda: site.engine)
    return create_app()


def browser(app: FastAPI, **more: Any) -> TestClient:
    return TestClient(app, base_url=HOME, headers=OWN, follow_redirects=False, **more)


def paths(app: FastAPI) -> list[tuple[str, str]]:
    return [
        (path, method) for path, methods in app.openapi()["paths"].items() for method in methods
    ]


def test_every_page_needs_a_session(app: FastAPI) -> None:
    client = browser(app)
    checked = 0
    for path, method in paths(app):
        if path in PUBLIC:
            continue
        address = re.sub(r"\{\w+\}", "1", path)
        answer = client.request(method, address)
        to_sign_in = answer.headers.get("location") == "/sign-in"
        assert answer.status_code in (303, 401) and (to_sign_in or answer.status_code == 401), (
            method,
            path,
            answer.status_code,
        )
        checked += 1
    assert checked > 20


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/healthz", 200),
        ("/sign-in", 200),
        ("/", 303),
        ("/nothing-here", 404),
        ("/docs", 404),
        ("/openapi.json", 404),
        ("/static/app.css", 200),
        ("/static/nothing.css", 404),
        ("/static/..%2fapp.py", 404),
        ("/mcp", 403),
    ],
)
def test_every_answer_has_the_security_headers(app: FastAPI, path: str, status: int) -> None:
    answer = browser(app).get(path)
    assert answer.status_code == status
    headers = answer.headers
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "unsafe" not in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "same-origin"
    assert headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert "camera=()" in headers["Permissions-Policy"]
    assert headers["Cache-Control"] == ("no-cache" if path.endswith("app.css") else "no-store")
    assert "Strict-Transport-Security" not in headers  # there is no HTTPS on this computer


def test_a_server_tells_browsers_to_stay_on_https(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBOPS_APP_URL", "https://jobs.example.org")
    monkeypatch.setenv("JOBOPS_ALLOWED_HOSTS", '["jobs.example.org"]')
    monkeypatch.setattr("jobops.web.app.make_engine", lambda: site.engine)
    get_settings.cache_clear()
    client = TestClient(create_app(), base_url="https://jobs.example.org")
    assert client.get("/sign-in").headers["Strict-Transport-Security"] == "max-age=31536000"


# --- error pages ------------------------------------------------------------------------


def test_an_unknown_address_says_nothing_about_the_inside(app: FastAPI) -> None:
    page = browser(app).get("/nothing-here", headers=PAGE)
    assert page.status_code == 404 and "This page does not exist" in page.text
    assert "JOBOPS_" not in page.text and ".env" not in page.text
    assert browser(app).get("/nothing-here").json() == {"detail": "Not Found"}


def test_a_crash_shows_no_details(app: FastAPI) -> None:
    secret = "asha@example.com"  # noqa: S105 - an address

    @app.get("/crash")
    def crash(number: int = 0) -> None:  # pyright: ignore[reportUnusedFunction]
        raise RuntimeError(f"no row for {secret}")

    client = browser(app, raise_server_exceptions=False)
    for headers in (PAGE, {}):
        answer = client.get("/crash", headers=headers)
        assert answer.status_code == 500
        assert "Something went wrong" in answer.text
        assert secret not in answer.text and "RuntimeError" not in answer.text
        assert "Traceback" not in answer.text
        assert "default-src 'self'" in answer.headers["Content-Security-Policy"]
    wrong = client.get(f"/crash?number={secret}")
    assert wrong.status_code == 422 and secret not in wrong.text


def test_a_failed_query_keeps_its_values_out_of_the_log(engine: Engine) -> None:
    ours = make_engine(engine.url.render_as_string(hide_password=False))
    with pytest.raises(SQLAlchemyError) as failed, ours.connect() as conn:
        conn.execute(
            text("SELECT * FROM no_such_table WHERE email = :e"), {"e": "asha@example.com"}
        )
    assert "asha@example.com" not in str(failed.value)
    ours.dispose()


# --- limits -----------------------------------------------------------------------------


def test_one_computer_cannot_try_many_accounts(site: Site) -> None:
    client = site.browser()

    def knock(n: int) -> int:
        form = {"email": f"user{n}@example.com", "password": "wrong password"}
        return client.post("/sign-in/password", data=form).status_code

    limit = Limiter(3, SIGN_IN_WITHIN)
    assert [limit.count("a", t) for t in range(4)] == [True, True, True, False]
    # Forms that are cheap to refuse count too
    for _ in range(SIGN_IN_TRIES - 1):
        assert client.post("/sign-up", data={"email": "x"}).status_code == 400
    assert knock(1) == 400
    assert knock(2) == 429
    assert client.get("/sign-in/google").status_code == 429
    assert client.get("/sign-in").status_code == 200  # looking is free
    assert client.post("/sign-out").status_code == 303  # and so is leaving
    site.now += SIGN_IN_WITHIN + timedelta(seconds=1)
    assert knock(3) == 400


def test_wrong_agent_keys_are_limited(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr("jobops.mcp_server.time.monotonic", lambda: now[0])
    client = browser(app)

    def call(token: str) -> int:
        return client.post("/mcp", headers={"Authorization": f"Bearer {token}"}).status_code

    for _ in range(limits.KEY_TRIES):
        assert call("w" * 40) == 403
    assert call("w" * 40) == 429
    assert call(TOKEN) == 429  # a right guess is not told apart
    now[0] += limits.KEY_WITHIN.total_seconds() + 1
    assert call("w" * 40) == 403


def test_a_limit_forgets_and_does_not_fill_the_memory() -> None:
    limit = Limiter(1, timedelta(seconds=10), most_clients=2)
    assert limit.count("a", 0) and not limit.count("a", 9) and limit.is_over("a", 9)
    assert limit.count("a", 10)  # the refused one did not count
    assert limit.count("b", 11) and limit.count("c", 12)
    assert not limit.is_over("a", 12)  # the oldest made room


@pytest.mark.parametrize(
    ("host", "client"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
        ("testclient", "testclient"),
    ],
)
def test_a_computer_is_known_by_its_address(host: str, client: str) -> None:
    assert client_of({"client": (host, 1)}) == client


def test_a_request_without_an_address_is_still_counted() -> None:
    assert client_of({"client": None}) == "unknown"


# --- what runs it -----------------------------------------------------------------------


def test_our_containers_have_no_rights_of_root() -> None:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))["services"]
    for name in ("app", "worker", "migrate"):
        assert services[name]["cap_drop"] == ["ALL"]
        assert services[name]["security_opt"] == ["no-new-privileges:true"]
    for service in services.values():
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:")


def test_ci_scans_for_vulnerabilities_and_secrets() -> None:
    folder = ROOT / ".github" / "workflows"
    ci = (folder / "ci.yml").read_text(encoding="utf-8")
    assert "gitleaks git" in ci and "/work/uv.lock" in ci
    weekly = yaml.safe_load((folder / "security.yml").read_text(encoding="utf-8"))
    assert "schedule" in weekly[True]  # YAML reads the key `on` as true
    for name in ("ci.yml", "image.yml", "security.yml"):
        workflow = (folder / name).read_text(encoding="utf-8")
        assert "--severity HIGH,CRITICAL --ignore-unfixed --exit-code 1" in workflow
