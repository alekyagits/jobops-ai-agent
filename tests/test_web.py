from fastapi.testclient import TestClient

from jobops import __version__
from jobops.web.app import create_app

client = TestClient(create_app())


def test_healthz() -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "version": __version__}


def test_index() -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.json()["app"] == "jobops"
