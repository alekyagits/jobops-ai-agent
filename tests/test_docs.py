"""The docs stay true: links resolve and every runbook and postmortem is listed (JOB-57), and
what the pages name exists (JOB-167)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jobops.settings import Settings
from jobops.sources import ADAPTERS
from jobops.web.sources import source_text

ROOT = Path(__file__).parents[1]
DOCS = ROOT / "docs"
PAGES = sorted(p for p in DOCS.rglob("*.md") if p.name != "template.md")
#: About the app as it is now. Decisions, postmortems and checks tell of their own day.
TOP = [ROOT / name for name in ("README.md", "CONTRIBUTING.md", "SECURITY.md")]
CURRENT = [*TOP, *sorted(p for p in (DOCS / "runbooks").glob("*.md") if p.name != "template.md")]
LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


def links(page: Path) -> list[str]:
    return [t for t in LINK.findall(page.read_text(encoding="utf-8")) if "://" not in t]


@pytest.mark.parametrize("page", [*PAGES, *TOP], ids=lambda p: p.name)
def test_links_resolve(page: Path) -> None:
    missing = [t for t in links(page) if not (page.parent / t).exists()]
    assert not missing


@pytest.mark.parametrize("folder", ["runbooks", "postmortems"])
def test_each_page_is_listed(folder: str) -> None:
    index = DOCS / folder / "README.md"
    pages = {p.name for p in index.parent.glob("*.md")} - {"README.md", "template.md"}
    assert pages
    assert pages <= set(links(index))


@pytest.mark.parametrize("page", sorted((DOCS / "runbooks").glob("*.md")), ids=lambda p: p.name)
def test_runbooks_follow_the_template(page: Path) -> None:
    if page.name in ("README.md", "telemetry.md"):  # an index and a reference
        return
    headings = re.findall(r"^## (.+)$", page.read_text(encoding="utf-8"), re.M)
    for needed in ("Symptoms", "Check", "Fix", "Verify"):
        assert needed in headings


@pytest.mark.parametrize("page", CURRENT, ids=lambda p: p.name)
def test_what_a_page_names_exists(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    targets = {t for rule in re.findall(r"^([a-z][\w -]*):", makefile, re.M) for t in rule.split()}
    assert set(re.findall(r"(?:`|^\s*)make ([a-z][\w-]*)", text, re.M)) <= targets

    files = re.findall(r"(?<![\w/.])(?:src/jobops|scripts|tests|docs)/[\w./-]+\.\w+", text)
    assert not [name for name in files if not (ROOT / name).exists()]

    modules = {
        ROOT / "src" / m.replace(".", "/") for m in re.findall(r"-m (jobops(?:\.\w+)*)", text)
    }
    assert not [
        m for m in modules if not m.with_suffix(".py").exists() and not (m / "__main__.py").exists()
    ]


def test_every_setting_is_in_the_example_file() -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    settings = {name.upper() for name in Settings.model_fields}
    settings -= {"DATABASE_URL", "POSTGRES_HOST"}  # set by compose, not by a person
    assert not {name for name in settings if not re.search(rf"\b{name}=", example)}


def test_every_job_source_is_in_the_readme() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8").casefold()
    shown = {name: source_text([name]).casefold() for name in ADAPTERS} | {"sitemap": "sitemap"}
    assert not {name for name, text in shown.items() if text not in readme}
