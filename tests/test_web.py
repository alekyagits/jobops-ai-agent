from fastapi.testclient import TestClient

from jobops import __version__
from jobops.web.app import create_app

client = TestClient(create_app())


def test_healthz() -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "version": __version__}


def test_static_files_are_served_by_the_app() -> None:
    for name in (
        "app.css",
        "auth.css",
        "auth.js",
        "google.svg",
        "icon.svg",
        "inter-latin.woff2",
        "htmx-2.0.11.min.js",
        "theme.js",
        "menu.js",
        "popover.js",
        "drawer.js",
        "search.js",
    ):
        assert client.get(f"/static/{name}").status_code == 200


def test_a_browser_asks_for_new_styles_each_time() -> None:
    first = client.get("/static/app.css")
    assert first.headers["Cache-Control"] == "no-cache"  # keep it, but ask before using it
    again = client.get("/static/app.css", headers={"If-None-Match": first.headers["ETag"]})
    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["Cache-Control"] == "no-cache"


def test_the_job_list_refuses_other_host_names() -> None:
    resp = client.get("/", headers={"Host": "jobs.example.com"})  # DNS rebinding
    assert resp.status_code == 421
