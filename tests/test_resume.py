"""Resume PDFs (JOB-52): what a tracking system reads is what the profile says, in order."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from pypdf import PdfReader

from jobops.db.models import ExperienceEntry
from jobops.profiles import ProfileError, ProfileFile, ResumeDetails, load_profile
from jobops.resume import build, full_resume, main, period, render

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"


def read(pdf: bytes) -> str:
    """The text as one line: where a line wraps does not matter."""
    return " ".join(" ".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages).split())


def role(key: str, start: str, end: str | None = None) -> ExperienceEntry:
    details = {"company": f"Company {key}", "start": start, **({"end": end} if end else {})}
    return ExperienceEntry(entry_id=key, kind="role", text=f"Job {key}", skills=[], details=details)


def test_the_text_reads_back_in_order() -> None:
    text = read(render(full_resume(load_profile(EXAMPLE))))
    expected = [
        "Asha Example",
        "Hyderabad, India | +91 00000 00000 | asha@example.com | github.com/example"
        " | linkedin.com/in/example",
        "Experience",
        "Software Engineering Intern, Acme Widgets (fictional) Jan 2025 - Jun 2025",
        "Cut CI time from 14 to 6 minutes by caching dependencies and splitting test jobs.",
        "Built a FastAPI service for internal inventory lookups used by 3 teams.",
        "Projects",
        "Homelab Kubernetes cluster",
        "Ran a 3-node k3s cluster with Terraform, Argo CD and Prometheus alerting.",
        "Skills Python, Kubernetes, Terraform",
        "Education",
        "B.Tech, Computer Science, Example University (fictional) Aug 2021 - May 2025",
        "CGPA 8.2 of 10",
    ]
    places = [text.find(part) for part in expected]
    assert -1 not in places, expected[places.index(-1)]
    assert places == sorted(places)


def test_the_pdf_is_tagged_titled_and_has_real_links() -> None:
    reader = PdfReader(io.BytesIO(render(full_resume(load_profile(EXAMPLE)))))
    assert reader.metadata and reader.metadata.title == "Asha Example - Resume"
    assert "/StructTreeRoot" in reader.root_object
    annotations = cast("list[Any]", reader.pages[0]["/Annots"])
    links = {a.get_object()["/A"]["/URI"] for a in annotations}
    assert links == {
        "mailto:asha@example.com",
        "https://github.com/example",
        "https://www.linkedin.com/in/example",
    }


def test_the_same_resume_gives_the_same_file() -> None:
    resume = full_resume(load_profile(EXAMPLE))
    assert render(resume) == render(resume)


@pytest.mark.parametrize(
    "line",
    [
        'Used #panic("no") and *stars*, _lines_, $x$, `code`, <label>, @ref and \\ slashes.',
        "C++, C#, .NET, CI/CD, 99.9% uptime, R&D, ~5 ms, 10 -> 5",
        "An efficient workflow for office traffic: fi fl ffi ffl",
        "= Not a heading",
    ],
)
def test_text_is_printed_as_it_is(line: str) -> None:
    resume = build("Asha", ResumeDetails(), [role("a", "2025-01")], {"a": [line]}, [line], [line])
    assert read(render(resume)).count(line) == 3


def test_long_resumes_lose_nothing_across_pages() -> None:
    lines = [f"Line number {i} of a long list that goes on to the next page." for i in range(90)]
    resume = build("Asha", ResumeDetails(), [role("a", "2025-01")], {"a": lines}, [])
    pdf = render(resume)
    assert len(PdfReader(io.BytesIO(pdf)).pages) > 1
    assert all(line in read(pdf) for line in lines)


def test_roles_are_newest_first_and_empty_parts_are_left_out() -> None:
    bank = [
        role("old", "2020-01", "2021-01"),
        role("now", "2022-01", "present"),
        role("new", "2023-01", "2024-01"),
    ]
    resume = build("Asha", ResumeDetails(), bank, {"old": [], "new": [], "now": []}, [])
    assert [i.title for i in resume.sections[0].entries] == ["Job now", "Job new", "Job old"]
    text = read(render(resume))
    for heading in ("Summary", "Projects", "Skills", "Education"):
        assert heading not in text


def test_periods() -> None:
    assert period("2025-01", "present") == "Jan 2025 - Present"
    assert period("2025-12", None) == "Dec 2025"
    assert period(None, None) == ""


@pytest.mark.parametrize(
    ("resume", "problem"),
    [
        ({"email": "not an address"}, "resume.email"),
        ({"links": ["javascript:alert(1)"]}, "resume.links.0"),
        ({"fax": "1"}, "resume.fax"),
        (
            {"education": [{"degree": "B", "school": "S", "start": "2025-01", "end": "2024-01"}]},
            "before it starts",
        ),
    ],
)
def test_bad_details_are_reported(tmp_path: Path, resume: dict[str, object], problem: str) -> None:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")) | {"resume": resume}
    path = tmp_path / "example.yaml"
    path.write_text(json.dumps(data, default=str), encoding="utf-8")
    with pytest.raises(ProfileError, match=problem.replace(".", r"\.")):
        load_profile(path)


def test_details_are_optional_and_dates_become_months() -> None:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    del data["resume"]
    assert ProfileFile.model_validate(data).resume == ResumeDetails()
    degree = {"degree": "B", "school": "S", "end": date(2025, 5, 1)}
    assert ResumeDetails.model_validate({"education": [degree]}).education[0].end == "2025-05"


def test_the_command_writes_a_pdf_and_says_what_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["resume"] = {"email": "asha@example.com"}
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "example.yaml").write_text(
        json.dumps(data, default=str), encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    main(["example"])
    assert (tmp_path / "resumes" / "example.pdf").read_bytes().startswith(b"%PDF-")
    assert "phone, education" in capsys.readouterr().out
