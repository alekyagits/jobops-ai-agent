"""The first pages of a new user: country and places, then a resume (JOB-103)."""

from __future__ import annotations

import logging
import os
import subprocess
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from io import BytesIO
from typing import Any

import pytest
import typst
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Onboarding, Profile, User
from jobops.onboarding import ChoiceError, choices, locations
from jobops.resume_text import LARGEST_FILE, ResumeError, extract, kind_of, read_resume
from jobops.settings import get_settings
from jobops.users import engine_for
from jobops.web.jobs import jobs_router

OWN = {"Sec-Fetch-Site": "same-origin"}
NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
LINES = [
    "Asha Example",
    "asha@example.com | +91 00000 00000",
    "DevOps Engineer, Example Corp, 2023 - 2025",
    "Cut the time of a CI pipeline from 14 to 6 minutes with caching and parallel test jobs.",
    "Ran a Kubernetes cluster with Terraform, Argo CD and Prometheus for three teams.",
    "Skills: Python, Kubernetes, Terraform, AWS, Docker, PostgreSQL",
]


def docx(lines: list[str] = LINES) -> bytes:
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    out = BytesIO()
    doc.save(out)
    return out.getvalue()


def pdf(lines: list[str] = LINES, pages: int = 1) -> bytes:
    page = "\n\n".join(line.replace("@", "\\@") for line in lines)
    made = typst.compile("\n#pagebreak()\n".join([page] * pages).encode(), format="pdf")
    assert isinstance(made, bytes)
    return made


def with_part(name: str, content: bytes) -> bytes:
    """A Word file with one part replaced or added."""
    out = BytesIO()
    with (
        zipfile.ZipFile(BytesIO(docx())) as old,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new,
    ):
        for item in old.namelist():
            if item != name:
                new.writestr(item, old.read(item))
        new.writestr(name, content)
    return out.getvalue()


def locked_pdf() -> bytes:
    writer = PdfWriter(clone_from=PdfReader(BytesIO(pdf())))
    writer.encrypt("secret", algorithm="RC4-128")
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


# --- reading a file ---------------------------------------------------------------------


@pytest.mark.parametrize("make", [docx, pdf])
def test_the_text_is_read(make: Any) -> None:
    text = " ".join(read_resume(make()).split())
    for line in LINES:
        assert line in text


HTML = b"<html><script>alert(1)</script></html>"


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        (b"", "Choose a file"),
        (HTML, "Upload a Word file"),
        (b"MZ" + b"\0" * 500, "Upload a Word file"),
        (b"\xd0\xcf\x11\xe0" + b"\0" * 500, "old Word file"),
        (b"%PDF-1.7\n" + b"x" * LARGEST_FILE, "larger than 5 MB"),
    ],
)
def test_the_content_tells_the_kind_of_file(data: bytes, problem: str) -> None:
    with pytest.raises(ResumeError, match=problem):
        kind_of(data)


def zipped(**parts: bytes) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in parts.items():
            z.writestr(name, content)
    return out.getvalue()


ENTITIES = (
    b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "'
    + b"ha" * 50
    + b'">'
    + b"".join(b'<!ENTITY %c "%s">' % (98 + i, (b"&%c;" % (97 + i)) * 50) for i in range(8))
    + b']><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    b"<w:body><w:p><w:r><w:t>&i;</w:t></w:r></w:p></w:body></w:document>"
)
OWN_FILE = (
    b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY f SYSTEM "file:///etc/passwd">]>'
    b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    b"<w:body><w:p><w:r><w:t>" + b"words " * 60 + b"&f;</w:t></w:r></w:p></w:body></w:document>"
)


@pytest.mark.parametrize(
    ("make", "problem"),
    [
        (lambda: zipped(readme=b"hello"), "Upload a Word file"),
        (lambda: b"PK\x03\x04 broken", "cannot be read"),
        (lambda: b"%PDF-1.7 broken", "cannot be read|hardly any text"),
        (lambda: docx(["Only this"]), "hardly any text"),
        (lambda: docx(["word " * 20_000]), "too long"),
        (lambda: pdf(pages=11), "more than 10 pages"),
        (locked_pdf, "password"),
        # 60 MB of zeros in a file of 60 KB
        (lambda: with_part("word/media/a.png", bytes(60 * 1024 * 1024)), "too large"),
        (lambda: with_part("word/document.xml", b" " * 11 * 1024 * 1024), "too large"),
        (lambda: with_part("word/document.xml", ENTITIES), "cannot be read|hardly any text"),
    ],
)
def test_a_file_that_will_not_do_is_explained(make: Any, problem: str) -> None:
    with pytest.raises(ResumeError, match=problem):
        read_resume(make())


def test_a_word_file_cannot_read_files_of_the_server() -> None:
    try:
        text = read_resume(with_part("word/document.xml", OWN_FILE))
    except ResumeError:
        return
    assert "root:" not in text


def test_the_reader_gets_no_settings_and_little_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_SECRET_KEY", "do-not-pass-on")
    seen: dict[str, Any] = {}

    def slow(command: list[str], **more: Any) -> None:
        seen.update(more)
        raise subprocess.TimeoutExpired(command, more["timeout"])

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(ResumeError, match="cannot be read"):
        read_resume(docx())
    assert seen["timeout"] <= 20
    assert {k.upper() for k in seen["env"]} <= {
        "PATH", "SYSTEMROOT", "LD_LIBRARY_PATH", "PYTHONIOENCODING",
    }  # fmt: skip
    assert any(k.startswith("JOBOPS_") for k in os.environ)


def test_the_text_is_clean() -> None:
    lines = [*LINES, "eﬃcient\u00a0work\u200b\u202e", "tab\there"]
    text = extract(docx(lines))
    assert "efficient work\ntab here" in text
    assert not any(c in text for c in "\0\u200b\u202e\u00a0")


# --- the pages --------------------------------------------------------------------------


class Newcomers:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        with Session(engine) as s:
            self.ids = {u.name: u.id for u in s.scalars(select(User))}

    def browser(self, monkeypatch: pytest.MonkeyPatch, name: str) -> TestClient:
        monkeypatch.setenv("JOBOPS_USER", name)
        get_settings.cache_clear()
        app = FastAPI()
        app.include_router(jobs_router(self.engine, clock=lambda: NOW))
        return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)

    def saved(self, name: str) -> Onboarding | None:
        with Session(self.engine, expire_on_commit=False) as s:
            return s.get(Onboarding, self.ids[name])


@pytest.fixture
def new(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Newcomers]:
    settings = {
        "JOBOPS_REGIONS": '["india"]',
        "JOBOPS_TARGET_LOCATIONS": "",
        "JOBOPS_GOOGLE_CLIENT_ID": "",
        "JOBOPS_GOOGLE_CLIENT_SECRET": "",
        "JOBOPS_SMTP_HOST": "",
        "JOBOPS_SMTP_USER": "",
        "JOBOPS_SMTP_PASSWORD": "",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(User).where(User.name.in_(["asha", "bela"])))
            s.commit()

    wipe()
    with Session(engine) as s:
        s.add_all([User(name="asha"), User(name="bela")])
        s.commit()
    yield Newcomers(engine)
    wipe()
    get_settings.cache_clear()


PLACES = {"region": "india", "place-india": ["Hyderabad"], "mode": ["remote", "hybrid"]}
SAVED = [
    {"city": "Hyderabad", "work_modes": ["remote", "hybrid"]},
    {"city": "India", "work_modes": ["remote"]},
]


def upload(client: TestClient, data: bytes, name: str = "cv.docx") -> Any:
    return client.post("/start/resume", files={"resume": (name, data)})


def test_from_the_first_page_to_the_resume(new: Newcomers, monkeypatch: pytest.MonkeyPatch) -> None:
    client = new.browser(monkeypatch, "asha")
    assert 'href="/start"' in client.get("/").text
    assert client.get("/start/resume").headers["location"] == "/start"  # one after the other
    page = client.get("/start").text
    assert "Hyderabad" in page and "Bengaluru" in page and "United States" not in page
    assert client.post("/start", data=PLACES).headers["location"] == "/start/resume"
    saved = new.saved("asha")
    assert saved is not None and (saved.region, saved.locations) == ("india", SAVED)

    done = upload(client, docx())
    assert (done.status_code, done.headers["location"]) == (303, "/start/check?uploaded=1")
    assert LINES[2] in client.get("/start/resume").text
    # Another place later keeps the resume; another file replaces it
    client.post("/start", data=PLACES | {"place-india": ["Bengaluru"]})
    page = client.get("/start").text
    assert 'value="Bengaluru" checked' in page and 'value="Hyderabad" checked' not in page
    assert LINES[2] in client.get("/start/resume").text
    upload(client, pdf([*LINES, "The second file"]), "cv.pdf")
    saved = new.saved("asha")
    assert saved is not None and "The second file" in (saved.resume_text or "")


def test_a_file_that_is_refused_keeps_the_earlier_one(
    new: Newcomers, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = new.browser(monkeypatch, "asha")
    client.post("/start", data=PLACES)
    upload(client, docx())
    refused = upload(client, HTML, "cv.pdf")
    assert refused.status_code == 400 and "Upload a Word file" in refused.text
    for size in (LARGEST_FILE + 1, LARGEST_FILE + 20_000):
        large = upload(client, b"%PDF-" + b"x" * size)
        assert large.status_code in (400, 413) and "larger than 5 MB" in large.text
    for odd in (
        client.post("/start/resume", data={"resume": "text"}),
        client.post("/start/resume", content=b"junk"),
        client.post("/start/resume", files=[("resume", ("a", docx())), ("resume", ("b", docx()))]),
        client.post("/start/resume", files={"other": ("cv.docx", docx())}),
    ):
        assert odd.status_code == 400 and "Choose a file" in odd.text
    saved = new.saved("asha")
    assert saved is not None and LINES[2] in (saved.resume_text or "")


def test_nobody_sees_the_answers_of_another(
    new: Newcomers, monkeypatch: pytest.MonkeyPatch
) -> None:
    asha = new.browser(monkeypatch, "asha")
    asha.post("/start", data=PLACES)
    upload(asha, docx())
    bela = new.browser(monkeypatch, "bela")
    assert bela.get("/start/resume").headers["location"] == "/start"
    assert "checked> Hyderabad" not in bela.get("/start").text
    assert upload(bela, docx()).headers["location"] == "/start"
    bela.post("/start/forget")
    assert new.saved("asha") is not None and new.saved("bela") is None
    # Nor can Bela write into Asha's row past the pages
    with pytest.raises(Exception, match="row-level security"):
        from jobops.onboarding import save_places

        save_places(engine_for(new.engine, new.ids["bela"]), new.ids["asha"], "india", [], NOW)


def test_the_answers_can_be_deleted(new: Newcomers, monkeypatch: pytest.MonkeyPatch) -> None:
    client = new.browser(monkeypatch, "asha")
    client.post("/start", data=PLACES)
    upload(client, docx())
    assert client.post("/start/forget").headers["location"] == "/"
    assert new.saved("asha") is None


def test_a_user_with_several_profile_files_goes_to_their_jobs(
    new: Newcomers, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(new.engine) as s:
        s.add_all(
            Profile(
                user_id=new.ids["asha"],
                slug=slug,
                name="Asha",
                experience_min=0,
                experience_max=3,
                source_file=f"{slug}.yaml",
                content_sha256="0" * 64,
            )
            for slug in ("asha-start", "asha-second")
        )
        s.commit()
    client = new.browser(monkeypatch, "asha")
    for page in ("/start", "/start/resume"):
        assert client.get(page).headers["location"] == "/"
    assert client.post("/start", data=PLACES).headers["location"] == "/"
    assert new.saved("asha") is None


def test_a_form_from_another_website_is_refused(
    new: Newcomers, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = new.browser(monkeypatch, "asha")
    for page in ("/start", "/start/resume", "/start/forget"):
        assert client.post(page, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_a_resume_is_not_html_and_not_logged(
    new: Newcomers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = new.browser(monkeypatch, "asha")
    client.post("/start", data=PLACES)
    with caplog.at_level(logging.DEBUG, logger="jobops"):
        upload(client, docx([*LINES, "<script>alert(1)</script>"]), "private-name.docx")
        upload(client, HTML, "private-name.docx")
    assert "<script>alert" not in client.get("/start/resume").text
    said = "".join(str(vars(r)) for r in caplog.records if r.name.startswith("jobops"))
    assert "a resume was uploaded" in said
    assert not any(x in said for x in ("private-name", "asha@example.com", "Example Corp"))


# --- countries --------------------------------------------------------------------------


def test_a_country_can_be_switched_on_and_off(
    new: Newcomers, monkeypatch: pytest.MonkeyPatch
) -> None:
    def regions(names: str, places: str = "") -> None:
        monkeypatch.setenv("JOBOPS_REGIONS", names)
        monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", places)

    regions('["india", "us"]')
    client = new.browser(monkeypatch, "bela")
    page = client.get("/start").text
    assert "United States" in page and "Anywhere in the country" in page
    form = {"region": "us", "place-us": ["United States"], "mode": ["remote", "onsite"]}
    # A place of the other country does not count
    client.post("/start", data=form | {"place-india": ["Hyderabad"]})
    saved = new.saved("bela")
    assert saved is not None and saved.region == "us"
    assert saved.locations == [{"city": "United States", "work_modes": ["remote", "onsite"]}]

    regions('["india"]')
    client = new.browser(monkeypatch, "bela")
    assert client.get("/start/resume").headers["location"] == "/start"  # pick again
    assert "Pick a country" in client.post("/start", data=form).text

    regions('["india", "us"]', '["Pune, India", "Remote, India", "Austin, TX, United States"]')
    get_settings.cache_clear()
    assert [(c.region.name, c.places) for c in choices()] == [
        ("india", ("Pune",)),
        ("us", ("Austin, TX",)),
    ]


@pytest.mark.parametrize(
    ("places", "modes", "problem"),
    [
        (["Hyderabad"], [], "way to work"),
        (["Hyderabad"], ["asleep"], "way to work"),
        ([], ["remote", "onsite"], "one place"),
        (["Atlantis"], ["onsite"], "one place"),
    ],
)
def test_a_choice_that_does_not_go_together(
    new: Newcomers, places: list[str], modes: list[str], problem: str
) -> None:
    with pytest.raises(ChoiceError, match=problem):
        locations("india", places, modes)


def test_only_remote_work_needs_no_city(new: Newcomers) -> None:
    assert locations("india", [], ["remote"]) == [{"city": "India", "work_modes": ["remote"]}]
