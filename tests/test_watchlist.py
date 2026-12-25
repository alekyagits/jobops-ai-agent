"""Watchlist YAML: the shipped file is valid, and sync keeps the company table in step."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Company
from jobops.settings import get_settings
from jobops.watchlist import (
    PUBLIC_BOARD_URL,
    Entry,
    WatchlistError,
    load,
    main,
    parse,
    sync,
    targets,
)


def test_shipped_watchlist_is_valid_and_covers_every_ats() -> None:
    entries = load()
    assert {e.ats for e in entries} == set(PUBLIC_BOARD_URL)
    assert sum(e.enabled for e in entries) >= 20
    assert all(e.note for e in entries if not e.enabled), "say why an entry is disabled"


def test_check_command_runs_without_a_database() -> None:
    main(["check"])


@pytest.mark.parametrize(
    "text",
    [
        "greenhouse:\n  - {name: X, board_slug: x\n",  # broken YAML
        "lever:\n  - {name: Y}\n",  # no board_slug
        "workday:\n  - {name: Z, board_slug: z}\n",  # unknown ATS
    ],
)
def test_check_command_fails_readably_on_a_bad_file(text: str, tmp_path: Path) -> None:
    bad = tmp_path / "watchlist.yaml"
    bad.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit) as info:
        main(["check", "--file", str(bad)])
    assert str(info.value).startswith(f"{bad}: INVALID\n  - ")


def test_parse_sets_ats_from_group_and_defaults() -> None:
    [e] = parse("lever:\n  - {name: Acme, board_slug: acme}\n")
    assert (e.ats, e.enabled, e.url) == ("lever", True, "https://jobs.lever.co/acme")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("workday:\n  - {name: A, board_slug: a}\n", "unknown ATS group"),
        ("lever: acme\n", "expected a list"),
        ("lever:\n  - acme\n", "expected a mapping"),
        ("lever:\n  - {name: A}\n", "board_slug"),
        ("lever:\n  - {name: A, board_slug: 'a b'}\n", "board_slug"),
        ("lever:\n  - {name: A, board_slug: a, color: red}\n", "color"),
        ("lever:\n  - {name: A, board_slug: a}\n  - {name: a, board_slug: b}\n", "duplicate"),
        ("lever:\n  - {name: A, board_slug: a}\n  - {name: B, board_slug: A}\n", "duplicate"),
        ("- just a list\n", "top level"),
    ],
)
def test_parse_rejects_bad_files(text: str, message: str) -> None:
    with pytest.raises(WatchlistError, match=message):
        parse(text)


def _rows(engine: Engine) -> dict[str, tuple[str, str | None, bool]]:
    with Session(engine) as s:
        return {c.name: (c.ats, c.board_slug, c.watchlist) for c in s.scalars(select(Company))}


def test_sync_adds_updates_disables_and_is_idempotent(engine: Engine) -> None:
    with Session(engine) as s:
        s.execute(delete(Company))
        s.commit()

    first = parse(
        "greenhouse:\n  - {name: Acme, board_slug: acme}\n"
        "lever:\n  - {name: Beta, board_slug: beta}\n  - {name: Gamma, board_slug: gamma}\n"
    )
    report = sync(engine, first)
    assert sorted(report.added) == ["Acme", "Beta", "Gamma"]
    assert _rows(engine)["Acme"] == ("greenhouse", "acme", True)

    assert str(sync(engine, first)) == ("added 0, updated 0, removed from watchlist 0, unchanged 3")

    second = parse(
        "ashby:\n  - {name: Acme, board_slug: acme-inc}\n"  # moved ATS
        "lever:\n  - {name: Beta, board_slug: beta, enabled: false, note: paused}\n"
    )  # Gamma dropped from the file
    report = sync(engine, second)
    assert sorted(report.updated) == ["Acme", "Beta"]
    assert report.removed == ["Gamma"]
    rows = _rows(engine)
    assert rows["Acme"] == ("ashby", "acme-inc", True)
    assert rows["Beta"] == ("lever", "beta", False)
    assert rows["Gamma"] == ("lever", "gamma", False)  # kept, not deleted

    with Session(engine) as s:
        acme = s.scalars(select(Company).where(Company.name == "Acme")).one()
        assert acme.careers_url == "https://jobs.ashbyhq.com/acme-inc"


def test_targets_lists_enabled_companies_for_one_ats(engine: Engine) -> None:
    with Session(engine) as s:
        s.execute(delete(Company))
        s.commit()
    sync(
        engine,
        [
            Entry(name="Zed", board_slug="zed", ats="lever"),
            Entry(name="Alpha", board_slug="alpha", ats="lever"),
            Entry(name="Off", board_slug="off", ats="lever", enabled=False, note="x"),
            Entry(name="Other", board_slug="other", ats="ashby"),
        ],
    )
    lever = targets(engine, "lever")
    assert [(t.name, t.board_slug) for t in lever] == [("Alpha", "alpha"), ("Zed", "zed")]
    assert all(t.company_id for t in lever)


def test_full_shipped_watchlist_syncs(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    with Session(engine) as s:
        s.execute(delete(Company))
        s.commit()
    entries = load()
    assert len(sync(engine, entries).added) == len(entries)
    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    get_settings.cache_clear()
    try:
        enabled = sum(len(targets(engine, ats)) for ats in PUBLIC_BOARD_URL)
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    assert enabled == sum(e.enabled for e in entries)
