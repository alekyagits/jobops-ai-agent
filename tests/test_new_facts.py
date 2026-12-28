"""What a person tells the chat goes into their experience bank, once they apply it (JOB-144)."""

from __future__ import annotations

import copy
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops import new_facts
from jobops.db.models import ExperienceEntry, Onboarding, Posting, Prescore, Profile
from jobops.details import confirm, from_profile, waiting
from jobops.new_facts import Fact, read
from jobops.profiles import WEB, sync_profiles
from jobops.resume_chat import CannotChat, apply, messages
from jobops.web.jobs import jobs_router
from test_resume_chat import (
    HTMX,
    NOW,
    RESUME,
    ROOT,
    SHORT,
    Agent,
    ids,
    saved,
    say,
)
from test_resume_chat import db as db  # the fixture

SKILL = {"kind": "skill", "text": "Snowflake"}
POINT = {
    "kind": "point",
    "parent": "role-acme-intern",
    "text": "Moved 12 reports to Snowflake.",
}
SKILLS = [*RESUME["skills"], {"category": "Databases", "items": ["Snowflake"]}]


def bank(engine: Engine) -> dict[str, ExperienceEntry]:
    with Session(engine, expire_on_commit=False) as s:
        return {e.text: e for e in s.scalars(select(ExperienceEntry))}


def told(**more: Any) -> dict[str, Any]:
    return {"reply": "Done.", "facts": [SKILL], "changes": {"skills": SKILLS}} | more


def test_a_new_skill_is_used_at_once_and_saved_on_apply(db: Engine) -> None:
    got = say(db, "I also use Snowflake", Agent(told()))
    assert got.changes[0] == {
        "section": new_facts.SECTION,
        "before": [],
        "after": ["Skill: Snowflake"],
    }
    assert got.new_facts and "Snowflake" not in bank(db)
    before = _profile(db).content_sha256
    assert apply(db, *ids(db), got.id, NOW) is True
    assert bank(db)["Snowflake"].kind == "skill"
    assert saved(db).resume["skills"] == SKILLS
    assert _profile(db).content_sha256 != before  # so the jobs are scored again
    # The bank has it now: said again, it is no news
    got = say(db, "I use Snowflake", Agent(told(changes={})))
    assert (got.changes, got.pages, got.new_facts) == ((), None, False)


def _profile(engine: Engine) -> Profile:
    with Session(engine, expire_on_commit=False) as s:
        return s.scalars(select(Profile)).one()


def test_a_point_belongs_to_a_job(db: Engine) -> None:
    words = "At Acme I moved 12 reports to Snowflake"
    got = say(db, words, Agent({"reply": "Saved.", "facts": [POINT]}))
    assert got.changes[0]["after"] == [f"Acme Widgets (fictional): {POINT['text']}"]
    apply(db, *ids(db), got.id, NOW)
    entry = bank(db)[POINT["text"]]
    assert (entry.kind, entry.parent_entry_id) == ("bullet", "role-acme-intern")
    assert "Snowflake" in entry.skills


@pytest.mark.parametrize(
    ("words", "fact", "why"),
    [
        ("Add what the job asks for", SKILL, "did not say that they know 'Snowflake'"),
        ("I use Snowflakes", SKILL, "did not say"),
        ("I moved reports to Snowflake", POINT, "did not say 12"),
        ("I moved 12 reports", POINT, "did not say Snowflake"),
        ("I moved 12 reports to Snowflake", POINT | {"parent": "role-x"}, "not a role or project"),
        ("Snowflake", {"kind": "job", "text": "Snowflake"}, "needs kind"),
        ("Snowflake", {"kind": "skill", "text": "Snowflake, Go"}, "without a comma"),
        ("Snowflake", {"kind": "point", "text": "Snowflake"}, "needs parent"),
    ],
)
def test_only_what_the_person_said(
    db: Engine,
    words: str,
    fact: dict[str, str],
    why: str,
) -> None:
    lie = {"reply": "Added.", "facts": [fact]}
    got = say(db, words, Agent(lie, lie))
    assert got.state == "failed" and why in (got.problem or "")


def test_open_facts_stay_until_they_are_taken_back(db: Engine) -> None:
    say(db, "I also use Snowflake", Agent(told()))
    agent = Agent({"reply": "Shorter.", "changes": {"summary": SHORT}})
    got = say(db, "Shorten the summary", agent)
    assert got.new_facts and "Skill: Snowflake" in str(got.changes)
    assert "Snowflake" in agent.told[0].split("<new_facts>")[1].split("</new_facts>")[0]
    # Without the fact, the resume may not name it either
    kept: dict[str, Any] = {"reply": "Gone.", "facts": []}
    agent = Agent(kept, kept | {"changes": {"skills": RESUME["skills"]}})
    got = say(db, "Take Snowflake out again", agent)
    assert "'Snowflake' is not in" in agent.told[1]
    assert not got.new_facts and "Snowflake" not in str(got.changes)
    got = say(db, "Undo it all", Agent({"reply": "OK", "changes": {"summary": RESUME["summary"]}}))
    assert (got.changes, got.pages) == ((), None)
    assert [m.decision for m in messages(db, *ids(db), NOW)] == ["replaced"] * 3 + [None]


def _on_the_web(engine: Engine) -> dict[str, Any]:
    """The person confirmed My details once, so there is a draft."""
    with Session(engine) as s:
        s.execute(update(Profile).values(source_file=WEB))
        profile = s.scalars(select(Profile)).one()
        draft = from_profile(profile, s.scalars(select(ExperienceEntry)).all())
        s.execute(delete(Onboarding))
        s.add(
            Onboarding(
                user_id=profile.user_id,
                region="india",
                locations=profile.locations,
                draft=draft,
                updated_at=NOW,
            )
        )
        s.commit()
    return draft


def _draft(engine: Engine) -> dict[str, Any]:
    with Session(engine) as s:
        return s.scalars(select(Onboarding.draft)).one() or {}


def test_confirming_my_details_later_keeps_the_facts(db: Engine) -> None:
    confirm(db, _profile(db).user_id, _on_the_web(db), NOW)
    words = "I use Snowflake: at Acme I moved 12 reports to it"
    got = say(db, words, Agent(told(facts=[SKILL, POINT])))
    apply(db, *ids(db), got.id, NOW + timedelta(hours=1))
    with Session(db) as s:  # in use at once, so My details asks for nothing
        assert not waiting(db, s.scalars(select(Onboarding)).one())
    draft = _draft(db)
    assert "Snowflake" in draft["skills"] and POINT["text"] in draft["jobs"][0]["points"]
    before = {k: e.entry_id for k, e in bank(db).items()}
    confirm(db, _profile(db).user_id, draft, NOW)
    assert {k: e.entry_id for k, e in bank(db).items()} == before


def test_a_changed_draft_is_not_guessed_at(db: Engine) -> None:
    draft = _on_the_web(db)
    draft["jobs"][0]["title"] = "Engineer"
    with Session(db) as s:
        s.execute(update(Onboarding).values(draft=draft))
        s.commit()
    words = "At Acme I moved 12 reports to Snowflake"
    got = say(db, words, Agent({"reply": "Saved.", "facts": [POINT]}))
    with pytest.raises(CannotChat, match="not confirmed yet"):
        apply(db, *ids(db), got.id, NOW)
    assert POINT["text"] not in bank(db) and _draft(db) == draft
    assert messages(db, *ids(db), NOW)[-1].pages  # still open, to apply afterwards


def test_a_profile_file_does_not_delete_them(db: Engine, tmp_path: Path) -> None:
    words = "I use Snowflake: at Acme I moved 12 reports to it"
    got = say(db, words, Agent(told(facts=[SKILL, POINT])))
    apply(db, *ids(db), got.id, NOW)
    example = ROOT / "profiles" / "example.yaml"
    sync_profiles(db, [example])
    assert {"Snowflake", POINT["text"]} <= set(bank(db))
    # Once the file has the skill itself, there is one of it
    text = example.read_text(encoding="utf-8")
    first = "    - id: s-python\n"
    text = text.replace(first, "    - {id: s-snow, name: Snowflake}\n" + first)
    (tmp_path / "example.yaml").write_text(text, encoding="utf-8")
    sync_profiles(db, [tmp_path / "example.yaml"])
    assert bank(db)["Snowflake"].entry_id == "s-snow"


def test_the_page_warns_and_scores_again(db: Engine) -> None:
    app = FastAPI()
    later = NOW + timedelta(minutes=1)
    app.include_router(jobs_router(db, clock=lambda: later))
    client = TestClient(app, base_url="http://127.0.0.1", follow_redirects=False)
    with Session(db) as s:
        s.execute(update(Posting).values(skills=["Snowflake"]))
        s.commit()
    got = say(db, "I also use Snowflake", Agent(told()))
    url = f"/jobs/{ids(db)[1]}/chat"
    assert "Apply only what is true" in client.get(url).text

    def points() -> float:
        with Session(db) as s:
            return float(s.scalars(select(Prescore.total)).one())

    before = points()
    done = client.post(f"{url}/{got.id}/apply", headers=HTMX)
    assert "saved to your experience bank" in done.text
    assert points() > before


def test_reading_facts() -> None:
    row = copy.deepcopy(SKILL) | {"text": " \u2022 Snow\nflake "}
    assert read([row, row]) == [Fact("skill", "Snow flake")]
    broken: list[object] = [{}, "x", [1], [SKILL] * 11, [{"kind": "skill", "text": ""}]]
    for bad in broken:
        with pytest.raises(ValueError, match="facts"):
            read(bad)
