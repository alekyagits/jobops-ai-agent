"""The chat about a tailored resume, and the helper that has it answered (JOB-143)."""

from __future__ import annotations

import copy
import json
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import (
    BaseResume,
    ChatTurn,
    ExperienceEntry,
    Posting,
    Profile,
    RoleResume,
    TailorRequest,
)
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import ResumeDetails, sync_profiles
from jobops.resume_chat import (
    LONGEST_MESSAGE,
    STOPPED,
    TIME_LIMIT,
    CannotChat,
    Message,
    apply,
    ask,
    compare,
    messages,
    take,
)
from jobops.role_tailoring.guards import Locked, guard
from jobops.scoring.prescore import score_stale
from jobops.tailor_helper import NoAnswer, chat_once, run_chat
from jobops.web.jobs import jobs_router

ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
OWN = {"Sec-Fetch-Site": "same-origin"}
HTMX = {**OWN, "HX-Request": "true"}
RESUME: dict[str, Any] = json.loads(
    (ROOT / "tests/fixtures/role_tailoring/devops_answer.json").read_text(encoding="utf-8")
)["resume"]
SHORT = "DevOps Engineer with Kubernetes work."


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    """One job with a tailored resume."""

    def wipe() -> None:
        with Session(engine) as s:
            for table in (RoleResume, Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [ROOT / "profiles" / "example.yaml"])
    posting = NormalizedPosting(
        source="greenhouse",
        external_id="1",
        company="Example Corp",
        title="DevOps Engineer",
        locations=("Hyderabad, India",),
        apply_url="https://boards.example.com/1",
        description_text="Run Kubernetes. JOB-TEXT",
        posted_at=NOW,
    )
    store_postings(engine, [posting])
    score_stale(engine, now=NOW)
    with Session(engine) as s:
        person, job = s.scalars(select(Profile)).one(), s.scalars(select(Posting.id)).one()
        me = person.id
        facts = json.dumps({k: v for k, v in RESUME.items() if k != "header"})
        base = f"{person.name}\nBASE-TEXT. {facts}"
        # As every saved resume, with the person's own contacts, employers and dates
        bank = s.scalars(select(ExperienceEntry)).all()
        locked = Locked(person.name, ResumeDetails.model_validate(person.resume), bank, base)
        made = guard({"resume": copy.deepcopy(RESUME)}, locked).data["resume"]
        s.add(
            BaseResume(
                profile_id=me, role="devops", text=base, source_file="x", content_sha256="0" * 64
            )
        )
        s.add(
            RoleResume(
                profile_id=me,
                posting_id=job,
                role="devops",
                status="ok",
                resume=made,
                extras={"match_report": {"keyword_coverage_percent": 50}},
                pages=1,
                region="india",
                agent="test-agent",
                model="test-model",
                created_at=NOW - timedelta(days=1),
            )
        )
        s.commit()
    yield engine
    wipe()


def ids(engine: Engine) -> tuple[int, int]:
    with Session(engine) as s:
        return s.scalars(select(Profile.id)).one(), s.scalars(select(Posting.id)).one()


def saved(engine: Engine) -> RoleResume:
    with Session(engine) as s:
        return s.scalars(select(RoleResume)).one()


class Agent:
    """Gives the answers it was made with, and keeps what it was told."""

    def __init__(self, *answers: dict[str, Any] | str) -> None:
        self.answers, self.told = list(answers), list[str]()

    def __call__(self, words: str) -> str:
        self.told.append(words)
        given = self.answers.pop(0)
        return given if isinstance(given, str) else json.dumps(given)


def say(engine: Engine, words: str, agent: Agent, now: datetime = NOW) -> Message:
    ask(engine, *ids(engine), words, now)
    assert chat_once(engine, agent, lambda: now)
    assert not agent.answers
    return messages(engine, *ids(engine), now)[-1]


def test_a_change_waits_for_the_person(db: Engine) -> None:
    agent = Agent({"reply": "Shorter now.", "changes": {"summary": SHORT}})
    got = say(db, "Shorten the summary", agent)
    assert (got.state, got.answer, got.pages, got.decision) == ("done", "Shorter now.", 1, None)
    assert got.changes[-1] == {
        "section": "Summary",
        "before": [RESUME["summary"]],
        "after": [SHORT],
    }
    assert saved(db).resume["summary"] == RESUME["summary"]
    apply(db, *ids(db), got.id, NOW)
    now = saved(db)
    assert now.resume["summary"] == SHORT and now.created_at == NOW
    assert now.extras["tools"]["used"] == ["Kubernetes"]
    assert now.extras["match_report"] == {"keyword_coverage_percent": 50}
    assert messages(db, *ids(db), NOW)[-1].decision == "applied"
    with pytest.raises(CannotChat, match="no longer open"):
        apply(db, *ids(db), got.id, NOW)


def test_the_agent_gets_the_persons_data_and_no_contacts(db: Engine) -> None:
    first = Agent({"reply": "Hello.", "changes": {"summary": SHORT}})
    say(db, "FIRST-WORDS", first)
    second = Agent({"reply": "It is fine."})
    got = say(db, "LAST-WORDS", second)
    assert (got.changes, got.pages, got.decision) == ((), None, None)
    [told] = second.told
    for text in ("JOB-TEXT", "BASE-TEXT", "FIRST-WORDS", "Hello.", "LAST-WORDS", "b-homelab-k8s"):
        assert text in told, text
    # the open proposal is what the person sees, so the next change starts from it
    assert SHORT in told.split("<resume>")[1].split("</resume>")[0]
    header = saved(db).resume["header"]
    assert header["email"] and header["name"]
    for name in ("email", "phone", "name", "linkedin", "github"):
        assert not header[name] or header[name] not in told, name


def test_a_second_change_adds_to_the_open_one(db: Engine) -> None:
    say(db, "Shorter", Agent({"reply": "Done.", "changes": {"summary": SHORT}}))
    skills = RESUME["skills"][1:]
    got = say(db, "No CI/CD line", Agent({"reply": "Done.", "changes": {"skills": skills}}))
    first, second = messages(db, *ids(db), NOW)
    assert (first.decision, first.pages) == ("replaced", None)
    assert {"Summary", "Skills"} <= {c["section"] for c in second.changes}
    apply(db, *ids(db), got.id, NOW)
    assert (saved(db).resume["summary"], saved(db).resume["skills"]) == (SHORT, skills)


def test_an_invented_fact_is_sent_back(db: Engine) -> None:
    lie = {"reply": "Added.", "changes": {"summary": "Cut costs by 93% with COBOL."}}
    truth = {"reply": "Your data does not have that number."}
    agent = Agent(lie, truth)
    got = say(db, "Say I cut costs by 93%", agent)
    assert (got.state, got.answer, got.changes) == ("done", truth["reply"], ())
    assert "93%" in agent.told[1].split("<refused>")[1]
    got = say(db, "Say it anyway", Agent(lie, lie))
    assert got.state == "failed" and "93%" in (got.problem or "")
    assert saved(db).resume["summary"] == RESUME["summary"]


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ("Sure!", "one JSON object"),
        ("[]", "one JSON object"),
        ({"changes": {}}, "reply is missing"),
        ({"reply": "x", "changes": {"header": {}}}, "not header"),
        ({"reply": "x", "changes": {"skills": "Go"}}, "skills"),
        ({"reply": "x", "changes": []}, None),
        ({"reply": "x", "pages": 3}, "1 or 2"),
    ],
)
def test_a_broken_answer(db: Engine, bad: dict[str, Any] | str, why: str | None) -> None:
    if why is None:
        assert say(db, "Hi", Agent(bad)).state == "done"
        return
    got = say(db, "Hi", Agent(bad, bad))
    assert got.state == "failed" and why in (got.problem or "")


def test_locked_facts_stay(db: Engine) -> None:
    jobs = copy.deepcopy(RESUME["experience"])
    jobs[0] |= {"title": "Chief Engineer", "start_date": "Jan 1999"}
    got = say(db, "Make me chief", Agent({"reply": "Done.", "changes": {"experience": jobs}}))
    assert "Chief Engineer" not in str(got.changes) and "1999" not in str(got.changes)


def test_the_length_can_change_and_is_kept(db: Engine) -> None:
    jobs = copy.deepcopy(RESUME["experience"])
    jobs[0]["bullets"] *= 25
    change = {"reply": "Done.", "changes": {"experience": jobs}}
    agent = Agent(change, change | {"pages": 2})
    got = say(db, "More points", agent)
    assert "takes 2 pages; shorten it to fit 1" in agent.told[1]
    assert got.pages == 2


def test_a_new_resume_closes_the_open_change(db: Engine) -> None:
    got = say(db, "Shorter", Agent({"reply": "Done.", "changes": {"summary": SHORT}}))
    me, job = ids(db)
    with Session(db) as s:
        s.add(
            TailorRequest(
                profile_id=me, posting_id=job, role="devops", state="working", requested_at=NOW
            )
        )
        s.commit()
    with pytest.raises(CannotChat, match="is being made"):
        apply(db, me, job, got.id, NOW)
    with Session(db) as s:
        s.execute(delete(TailorRequest))
        s.scalars(select(RoleResume)).one().created_at = NOW
        s.commit()
    assert messages(db, me, job, NOW)[-1].decision == "outdated"
    with pytest.raises(CannotChat, match="changed since"):
        apply(db, me, job, got.id, NOW)


def test_one_message_at_a_time(db: Engine) -> None:
    me, job = ids(db)
    for words, why in (("  ", "Write"), ("x" * (LONGEST_MESSAGE + 1), "too long")):
        with pytest.raises(CannotChat, match=why):
            ask(db, me, job, words, NOW)
    ask(db, me, job, "One", NOW)
    with pytest.raises(CannotChat, match="still being answered"):
        ask(db, me, job, "Two", NOW)
    soon, late = NOW + timedelta(minutes=1), NOW + TIME_LIMIT + timedelta(minutes=2)
    assert messages(db, me, job, soon)[0].no_helper
    assert take(db, NOW) is not None
    assert take(db, NOW) is None
    assert messages(db, me, job, late)[0].problem == STOPPED
    ask(db, me, job, "Two", late)
    assert [m.state for m in messages(db, me, job, late)] == ["failed", "waiting"]


def test_without_a_resume_there_is_nothing_to_change(db: Engine) -> None:
    with Session(db) as s:
        s.execute(delete(RoleResume))
        s.commit()
    with pytest.raises(CannotChat, match="Tailor a resume"):
        ask(db, *ids(db), "Hi", NOW)


def test_a_stopped_helper_and_a_silent_agent_say_so(db: Engine) -> None:
    def stopped(words: str) -> str:
        raise KeyboardInterrupt

    def silent(words: str) -> str:
        raise NoAnswer("The agent could not start.")

    ask(db, *ids(db), "Hi", NOW)
    with pytest.raises(KeyboardInterrupt):
        chat_once(db, stopped, lambda: NOW)
    ask(db, *ids(db), "Hi", NOW)
    assert chat_once(db, silent, lambda: NOW)
    assert [m.problem for m in messages(db, *ids(db), NOW)] == [
        STOPPED,
        "The agent could not start.",
    ]
    assert not chat_once(db, silent, lambda: NOW)


def test_the_agent_starts_without_any_server() -> None:
    script = "import sys;print(open(sys.argv[1]).read(), sys.stdin.read())"
    said = run_chat([sys.executable, "-c", script, "{mcp}"], "the task")
    assert said.split() == ['{"mcpServers":', "{}}", "the", "task"]
    with pytest.raises(NoAnswer, match="could not start"):
        run_chat(["no-such-program"], "x")
    with pytest.raises(NoAnswer, match="oops"):
        run_chat([sys.executable, "-c", "import sys;sys.exit('oops')"], "x")


def test_nothing_changes_unseen() -> None:
    """Every text of a resume is in what the person compares."""

    def texts(value: Any, path: tuple[str | int, ...] = ()) -> Iterator[tuple[str | int, ...]]:
        if isinstance(value, dict):
            for key, inner in value.items():  # pyright: ignore[reportUnknownVariableType]
                yield from texts(inner, (*path, str(key)))  # pyright: ignore[reportUnknownArgumentType]
        elif isinstance(value, list):
            for i, inner in enumerate(value):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
                yield from texts(inner, (*path, i))
        else:
            yield path

    full = copy.deepcopy(RESUME) | {
        "achievements": ["Won."],
        "certifications": [{"name": "A", "issuer": "B", "date": "C", "credential_id": "D"}],
    }
    assert compare(full, full) == []
    for path in texts(full):
        changed = copy.deepcopy(full)
        inner: Any = changed
        for step in path[:-1]:
            inner = inner[step]
        inner[path[-1]] = "OTHER"
        assert "OTHER" in str(compare(full, changed)), path


# --- the page ---------------------------------------------------------------------------


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1", follow_redirects=False)


def test_a_conversation_on_the_page(db: Engine, client: TestClient) -> None:
    page = f"/jobs/{ids(db)[1]}"
    url = f"{page}/chat?profile=example"
    assert client.get(url).status_code == 404
    unknown = client.post("/jobs/999999999/chat?profile=example", data={"words": "x"}, headers=OWN)
    assert unknown.status_code == 404
    assert "Change this resume" in client.get(page).text
    shown = client.post(url, data={"words": "Make it <b>short</b>"}, headers=HTMX).text
    assert "Make it &lt;b&gt;short&lt;/b&gt;" in shown and 'hx-trigger="every 2s"' in shown
    assert 'hx-swap-oob="true"' in shown  # an empty box for the next message
    again = client.post(url, data={"words": "KEEP-ME"}, headers=HTMX).text
    assert "still being answered" in again and "KEEP-ME</textarea>" in again
    assert chat_once(db, Agent({"reply": "OK <i>", "changes": {"summary": SHORT}}), lambda: NOW)
    shown = client.get(url).text
    assert "OK &lt;i&gt;" in shown and f"<ins>{SHORT}</ins>" in shown
    assert "every 2s" not in shown and "chat-words" not in shown  # what is typed stays
    [button] = re.findall(r'hx-post="([^"]+/apply[^"]*)"', shown)
    assert client.post(button, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    done = client.post(button, headers=HTMX)
    assert done.headers["HX-Refresh"] == "true" and "Applied to your resume" in done.text
    assert saved(db).resume["summary"] == SHORT
    late = client.post(button, headers=HTMX)
    assert "no longer open" in late.text and "HX-Refresh" not in late.headers
    assert client.post(button, headers=OWN).status_code == 409


def test_discarding_and_no_javascript(db: Engine, client: TestClient) -> None:
    me, job = ids(db)
    sent = client.post(f"/jobs/{job}/chat?profile=example", data={"words": "Hi"}, headers=OWN)
    assert (sent.status_code, sent.headers["location"]) == (
        303,
        f"/jobs/{job}?profile=example#chat",
    )
    assert chat_once(db, Agent({"reply": "OK", "changes": {"summary": SHORT}}), lambda: NOW)
    turn = messages(db, me, job, NOW)[0].id
    url = f"/jobs/{job}/chat/{turn}"
    assert client.post(f"{url}/keep", headers=OWN).status_code == 404
    assert client.post(f"/jobs/{job}/chat/x/apply", headers=OWN).status_code == 404
    assert client.post(f"{url}/discard", headers=OWN).status_code == 303
    assert "Discarded" in client.get(f"/jobs/{job}").text
    assert saved(db).resume["summary"] == RESUME["summary"]
    with Session(db) as s:
        assert s.scalars(select(ChatTurn.decision)).one() == "discarded"
