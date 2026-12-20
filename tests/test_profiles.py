"""Profiles and experience bank (JOB-36): validation on load and sync to the database."""

from __future__ import annotations

import copy
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import ExperienceEntry, Profile
from jobops.profiles import (
    ProfileError,
    entries,
    load_profile,
    main,
    profile_files,
    sync_profiles,
)

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
BASE: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def write(tmp: Path, data: dict[str, Any], name: str | None = None) -> Path:
    path = tmp / (name or f"{data['profile']['id']}.yaml")
    text: str = yaml.safe_dump(data, sort_keys=False)  # pyright: ignore[reportUnknownMemberType]
    path.write_text(text, encoding="utf-8")
    return path


def variant(slug: str = "asha") -> dict[str, Any]:
    data = copy.deepcopy(BASE)
    data["profile"]["id"] = slug
    return data


def problems(tmp: Path, data: dict[str, Any], name: str | None = None) -> str:
    with pytest.raises(ProfileError) as info:
        load_profile(write(tmp, data, name))
    return " | ".join(info.value.problems)


# --- validation ----------------------------------------------------------------------


def test_the_committed_example_passes() -> None:
    pf = load_profile(EXAMPLE)
    assert pf.profile.id == "example"
    assert sum(pf.profile.weights.model_dump().values()) == 100
    assert len(entries(pf.experience_bank)) == 43


def test_cities_use_the_same_spelling_as_postings(tmp_path: Path) -> None:
    pf = load_profile(write(tmp_path, variant()))
    assert [loc.city for loc in pf.profile.locations] == ["Hyderabad", "Bengaluru", "India"]


def test_weights_must_add_up_to_100(tmp_path: Path) -> None:
    data = variant()
    data["profile"]["weights"]["freshness"] = 10
    assert "weights add up to 105, not 100" in problems(tmp_path, data)


def test_band_must_be_ordered(tmp_path: Path) -> None:
    data = variant()
    data["profile"]["experience_band"] = {"min_years": 5, "max_years": 2}
    assert "min_years is larger than max_years" in problems(tmp_path, data)


def test_bank_ids_are_unique_across_the_whole_bank(tmp_path: Path) -> None:
    data = variant()
    data["experience_bank"]["skills"][0]["id"] = "b-acme-ci"  # same id as a bullet
    assert "duplicate experience-bank id: b-acme-ci" in problems(tmp_path, data)


@pytest.mark.parametrize("bad_id", ["Has Space", "UPPER", "-leading", ""])
def test_ids_are_simple_slugs(tmp_path: Path, bad_id: str) -> None:
    data = variant()
    data["experience_bank"]["projects"][0]["id"] = bad_id
    assert "experience_bank.projects.0.id" in problems(tmp_path, data)


def test_typos_in_keys_are_caught(tmp_path: Path) -> None:
    data = variant()
    data["profile"]["target_role"] = data["profile"].pop("target_roles")
    found = problems(tmp_path, data)
    assert "profile.target_role: Extra inputs are not permitted" in found
    assert "profile.target_roles: Field required" in found


def test_every_problem_is_reported_at_once(tmp_path: Path) -> None:
    data = variant()
    data["profile"]["weights"]["skills"] = 0
    data["profile"]["locations"][0]["work_modes"] = ["sometimes"]
    data["experience_bank"]["roles"][0]["start"] = "Jan 2025"
    assert len(problems(tmp_path, data).split(" | ")) == 3


def test_role_dates(tmp_path: Path) -> None:
    data = variant()
    data["experience_bank"]["roles"][0]["start"] = date(2025, 1, 15)  # YAML reads this as a date
    data["experience_bank"]["roles"][0]["end"] = "present"
    pf = load_profile(write(tmp_path, data))
    assert pf.experience_bank.roles[0].start == "2025-01"

    data["experience_bank"]["roles"][0]["end"] = "2024-12"
    assert "ends (2024-12) before it starts (2025-01)" in problems(tmp_path, data)


def test_file_name_must_match_the_profile_id(tmp_path: Path) -> None:
    assert "name the file asha.yaml" in problems(tmp_path, variant(), name="someone.yaml")


def test_unreadable_yaml(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("profile: [unclosed", encoding="utf-8")
    with pytest.raises(ProfileError, match="cannot read"):
        load_profile(path)


def test_example_is_skipped_unless_asked(tmp_path: Path) -> None:
    (tmp_path / "example.yaml").write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    write(tmp_path, variant())
    assert [p.name for p in profile_files(tmp_path)] == ["asha.yaml"]
    assert len(profile_files(tmp_path, include_example=True)) == 2


# --- sync ----------------------------------------------------------------------------


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        s.execute(delete(Profile))
        s.commit()
    return engine


def bank(engine: Engine, slug: str = "asha") -> dict[str, ExperienceEntry]:
    with Session(engine, expire_on_commit=False) as s:
        rows = s.scalars(select(ExperienceEntry).join(Profile).where(Profile.slug == slug)).all()
        return {e.entry_id: e for e in rows}


def test_sync_writes_profile_and_entries_with_profile_id(clean: Engine, tmp_path: Path) -> None:
    report = sync_profiles(clean, [write(tmp_path, variant())])
    assert (report.profiles, report.added, report.updated, report.removed) == (["asha"], 43, 0, 0)
    with Session(clean) as s:
        profile = s.scalars(select(Profile)).one()
        assert profile.target_roles[0] == "Software Engineer"
        assert profile.weights["role_fit"] == 30
        assert {loc["city"] for loc in profile.locations} == {"Hyderabad", "Bengaluru", "India"}
        assert {e.profile_id for e in profile.entries} == {profile.id}
    rows = bank(clean)
    assert rows["b-acme-ci"].kind == "bullet"
    assert rows["b-acme-ci"].parent_entry_id == "role-acme-intern"
    assert rows["b-acme-ci"].metric == "CI time -57%"
    assert rows["role-acme-intern"].details["company"] == "Acme Widgets (fictional)"
    assert rows["s-python"].details == {"level": "strong"}


def test_sync_again_changes_nothing(clean: Engine, tmp_path: Path) -> None:
    path = write(tmp_path, variant())
    sync_profiles(clean, [path])
    report = sync_profiles(clean, [path])
    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert report.unchanged_profiles == ["asha"]


def test_the_file_is_the_source_of_truth(clean: Engine, tmp_path: Path) -> None:
    data = variant()
    sync_profiles(clean, [write(tmp_path, data)])
    role = data["experience_bank"]["roles"][0]
    role["bullets"][0]["text"] = "Cut CI time from 14 to 5 minutes."  # changed
    role["bullets"].pop(1)  # removed
    data["experience_bank"]["skills"].append({"id": "s-bash", "name": "Bash", "level": "familiar"})

    report = sync_profiles(clean, [write(tmp_path, data)])

    assert (report.added, report.updated, report.removed) == (1, 1, 1)
    rows = bank(clean)
    assert rows["b-acme-ci"].text == "Cut CI time from 14 to 5 minutes."
    assert "b-acme-api" not in rows and "s-bash" in rows


def test_one_bad_file_writes_nothing(clean: Engine, tmp_path: Path) -> None:
    good = write(tmp_path, variant("asha"))
    broken = variant("ravi")
    broken["profile"]["weights"]["skills"] = 0
    with pytest.raises(ProfileError):
        sync_profiles(clean, [good, write(tmp_path, broken)])
    with Session(clean) as s:
        assert s.scalars(select(Profile)).all() == []


def test_profiles_are_separate(clean: Engine, tmp_path: Path) -> None:
    sync_profiles(clean, [write(tmp_path, variant("asha")), write(tmp_path, variant("ravi"))])
    assert bank(clean, "asha").keys() == bank(clean, "ravi").keys()
    assert {e.profile_id for e in bank(clean, "asha").values()} != {
        e.profile_id for e in bank(clean, "ravi").values()
    }


# --- CLI -----------------------------------------------------------------------------


def test_check_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(tmp_path, variant())
    main(["check", "--dir", str(tmp_path)])
    assert "asha.yaml: ok (asha, 43 bank entries, base resumes: none)" in capsys.readouterr().out

    broken = variant("ravi")
    broken["profile"]["weights"]["skills"] = 0
    write(tmp_path, broken)
    with pytest.raises(SystemExit):
        main(["check", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "ravi.yaml: INVALID" in out and "weights add up to 70" in out


def test_sync_cli(
    clean: Engine,
    db_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(tmp_path, variant())
    monkeypatch.setenv("DATABASE_URL", db_url)
    from jobops.settings import get_settings

    get_settings.cache_clear()
    try:
        main(["sync", "--dir", str(tmp_path)])
    finally:
        get_settings.cache_clear()
    assert "synced asha: 43 entries added, 0 updated, 0 removed" in capsys.readouterr().out


def test_no_files_says_what_to_do(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=r"copy example\.yaml"):
        main(["sync", "--dir", str(tmp_path)])
