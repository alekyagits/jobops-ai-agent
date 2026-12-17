"""The docs stay usable: links resolve, and every runbook and postmortem is listed (JOB-57)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
DOCS = ROOT / "docs"
PAGES = sorted(p for p in DOCS.rglob("*.md") if p.name != "template.md")
LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


def links(page: Path) -> list[str]:
    return [t for t in LINK.findall(page.read_text(encoding="utf-8")) if "://" not in t]


@pytest.mark.parametrize("page", [*PAGES, ROOT / "README.md"], ids=lambda p: p.name)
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
