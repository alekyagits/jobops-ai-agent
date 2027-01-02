"""Two people use JobOps, and neither can see or change what belongs to the other (JOB-100).

Asha has something in every personal table. Every page, button and tool is then used by Bela
with Asha's names and numbers. The pages, tools and tables are listed by the code itself, so
one added later is tried too.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, func, select, text, update
from sqlalchemy.exc import DBAPIError, NoResultFound, ProgrammingError
from sqlalchemy.orm import Session

from jobops import resume_chat
from jobops.accounts import find_key, new_key
from jobops.db.models import (
    AgentScore,
    Base,
    BaseResume,
    ChatTurn,
    EvalResult,
    InboxRole,
    JobEmail,
    JobEmailCandidate,
    Onboarding,
    Posting,
    PostingSource,
    Prescore,
    Profile,
    RoleResume,
    TailoredOutput,
    TailorRequest,
    User,
)
from jobops.decisions import decide
from jobops.mail_suggestions import accept, choose, ignore, overview
from jobops.mailbox import MailboxError, check
from jobops.manual import JobForm, add_job
from jobops.mcp_server import AGENT_HEADER, TOOLS, create_server, http_app
from jobops.notes import save_note
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import ProfileError, sync_profiles
from jobops.scoring.prescore import score_stale
from jobops.scoring.ranking import list_profiles
from jobops.settings import Settings, get_settings
from jobops.tailor_helper import mcp_config, whose
from jobops.tailor_requests import take
from jobops.tracker import move
from jobops.users import UnknownUser, current_person, engine_for
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
OWN = {"Sec-Fetch-Site": "same-origin"}
SHARED, PRIVATE = "Site Reliability Engineer", "Platform Engineer"
#: In every text of Asha's
MARK = "only-for-asha"
FORM = {"title": PRIVATE, "company": "Example Corp", "location": "Pune", "description": MARK * 20}


def lines(words: str) -> dict[str, Any]:
    line = {"text": words, "bank_ids": ["b-homelab-k8s"]}
    section = {"entry_id": "proj-homelab", "bullets": [line]}
    return {"summary": [line], "sections": [section], "skills": [line], "notes": [line]}


#: Tables with rows that belong to one person; and those that anyone may read, or nobody.
PERSONAL = {
    "app_user",
    "profile",
    "experience_entry",
    "base_resume",
    "prescore",
    "eval_result",
    "agent_score",
    "application",
    "application_event",
    "job_note",
    "tailored_output",
    "role_resume",
    "tailor_request",
    "chat_turn",
    "eval_label",
    "job_email",
    "job_email_candidate",
    "onboarding",
    "inbox_role",
}
PARTLY_SHARED = {"posting", "posting_source", "job_skills"}
SHARED_TABLES = {"company"}
SYSTEM_ONLY = {
    "run",
    "inbox_run",
    "link_check",
    "backup_run",
    "raw_fetch",
    "discovered_company",
    "user_session",
    "agent_key",
    "connected_mailbox",
    "user_password",
    "email_link",
    "sign_in_try",
    "authenticator",
    "backup_code",
    "pending_sign_in",
    "access_request",
    "account_event",
}


def profile_file(folder: Path, slug: str) -> Path:
    path = folder / f"{slug}.yaml"
    source = EXAMPLE.read_text(encoding="utf-8")
    source = source.replace("id: example", f"id: {slug}", 1)
    path.write_text(source.replace("asha@", f"{slug}@"), encoding="utf-8")  # each their own
    return path


class People:
    """Ids of Asha's things, and an engine for each person."""

    def __init__(self, system: Engine) -> None:
        self.system = system
        with Session(system) as s:
            users = {u.name: u.id for u in s.scalars(select(User))}
            self.profiles = {p.slug: p.id for p in s.scalars(select(Profile))}
            self.jobs = {p.title: p.id for p in s.scalars(select(Posting))}
            self.turn = s.scalar(select(func.max(ChatTurn.id))) or 1
            self.emails = {e.subject: e.id for e in s.scalars(select(JobEmail))}
        self.asha, self.bela = users["owner"], users["bela"]
        self.as_asha = engine_for(system, self.asha)
        self.as_bela = engine_for(system, self.bela)

    def ashas_rows(self) -> dict[str, list[str]]:
        """Everything of hers."""
        with self.as_asha.connect() as conn:
            return {
                table: sorted(
                    conn.scalars(text(f"SELECT to_jsonb(t)::text FROM {table} t"))  # noqa: S608
                )
                for table in sorted(PERSONAL)
            }


@pytest.fixture
def people(engine: Engine, tmp_path: Path) -> Iterator[People]:
    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(User).where(User.name != "owner"))
            for table in (Profile, JobEmail, Posting, Onboarding):
                s.execute(delete(table))
            s.commit()

    wipe()
    with Session(engine) as s:
        s.add(User(name="bela"))
        s.commit()
    sync_profiles(engine, [profile_file(tmp_path, "asha")], "owner")
    sync_profiles(engine, [profile_file(tmp_path, "bela")], "bela")
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id="1",
                company="Example Corp",
                title=SHARED,
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                description_text="Run Kubernetes.",
                posted_at=NOW,
            )
        ],
    )
    score_stale(engine, now=NOW)
    with Session(engine) as s:
        owner = s.scalars(select(User.id).where(User.name == "owner")).one()
        asha = s.scalars(select(Profile).where(Profile.slug == "asha")).one()
        asha.name = MARK
        asha.target_roles = [MARK]
        s.commit()
    add_job(engine, JobForm.from_values(FORM), NOW, owner)
    fill(People(engine))
    yield People(engine)
    wipe()


def fill(p: People) -> None:
    """Something of Asha's in every table."""
    asha, job = p.profiles["asha"], p.jobs[SHARED]
    decide(p.system, asha, job, "applied", NOW)
    decide(p.system, asha, p.jobs[PRIVATE], "applied", NOW)
    move(p.system, asha, p.jobs[PRIVATE], "interviewing", NOW)
    save_note(p.system, asha, job, MARK, NOW)
    parts = dict.fromkeys(("role_fit", "skills", "experience", "location", "freshness"), 1.0)
    by: dict[str, Any] = {"profile_id": asha, "posting_id": job}
    author: dict[str, Any] = {"agent": "test-agent", "model": MARK}
    with Session(p.system) as s:
        email = JobEmail(user_id=p.asha, kind="interview", **mail(1, f"{MARK} matched"))
        s.add_all(
            [
                BaseResume(
                    profile_id=asha,
                    role="sre",
                    text=MARK,
                    source_file=MARK,
                    content_sha256="0" * 64,
                ),
                AgentScore(**by, **author, **parts, total=5, why=MARK, inputs_sha256="0" * 64),
                TailoredOutput(**by, **author, content=lines(MARK), bank_ids=[MARK]),
                RoleResume(
                    **by,
                    **author,
                    role="sre",
                    status="error",
                    resume={},
                    extras={"warnings": [MARK], "match_report": {}},
                ),
                TailorRequest(**by, role="sre", state="waiting", requested_at=NOW),
                ChatTurn(**by, asked=MARK, state="waiting", asked_at=NOW),
                InboxRole(
                    **by,
                    company_key="example",
                    official_url="https://example.com/1",
                    title=MARK,
                    fit="in_band",
                    status="live",
                    sponsorship="unstated",
                    why=MARK,
                    notes=MARK,
                    last_verified=NOW.date(),
                    reported_at=NOW,
                ),
                EvalResult(
                    profile_id=asha,
                    labelled=1,
                    good=1,
                    maybe=0,
                    bad=0,
                    precision_at_10=1,
                    good_in_bottom_half=0,
                    rules_version=1,
                    weights={},
                    details={"top": MARK},
                ),
                Onboarding(
                    user_id=p.asha, region=MARK, locations=[], resume_text=MARK, updated_at=NOW
                ),
                email,
                JobEmail(user_id=p.asha, kind="unclear", **mail(2, f"{MARK} unmatched")),
            ]
        )
        s.flush()
        application = s.scalar(text("SELECT id FROM application WHERE state = 'applied'"))
        s.add(JobEmailCandidate(job_email_id=email.id, application_id=application))
        s.commit()


def mail(uid: int, subject: str) -> dict[str, Any]:
    return {
        "mailbox": "INBOX",
        "uid_validity": 1,
        "uid": uid,
        "message_id": f"<{uid}@example.com>",
        "sender": MARK,
        "subject": subject,
        "received_at": NOW,
        "matched_at": NOW,
    }


@pytest.fixture
def sign_in(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    def become(name: str) -> None:
        monkeypatch.setenv("JOBOPS_USER", name)
        get_settings.cache_clear()

    yield become
    get_settings.cache_clear()


@pytest.fixture
def client(people: People) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(people.system, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)


def test_asha_has_something_in_every_table(people: People) -> None:
    """Or the tests below would prove nothing."""
    assert {t for t, rows in people.ashas_rows().items() if not rows} == set()


# --- pages and buttons ------------------------------------------------------------------


def every_request(p: People) -> list[tuple[str, str]]:
    """Method and address of every route, with Asha's numbers in it."""
    values = {
        "posting_id": [str(p.jobs[SHARED]), str(p.jobs[PRIVATE])],
        "email_id": [str(e) for e in p.emails.values()],
        "stage": ["interviewing", "rejected"],
        "action": ["save", "skip", "applied", "undo", "retract", "closed", "reopen"],
        "name": ["owner"],
        "request_id": ["1"],
        "turn_id": [str(p.turn)],
        "choice": ["apply", "discard"],
    }
    app = FastAPI()
    app.include_router(jobs_router(p.system))
    found: list[tuple[str, str]] = []
    for route, methods in app.openapi()["paths"].items():
        if route.startswith("/sign-"):  # nobody's data: test_sign_in.py
            continue
        paths = [route]
        for name in re.findall(r"{(\w+)}", route):
            paths = [x.replace(f"{{{name}}}", v) for x in paths for v in values[name]]
        found += [(method.upper(), path) for method in methods for path in paths]
    return found


#: They have a form, not a person's data, and open for the first profile of the visitor.
FORMS = {"/add", "/add/read"}


@pytest.mark.parametrize("who", ["asha", "bela", ""])
def test_no_page_or_button_reaches_ashas_data(
    people: People, client: TestClient, sign_in: Callable[[str], None], who: str
) -> None:
    """Bela asks with Asha's profile in the address, with their own, and with none."""
    sign_in("bela")
    before = people.ashas_rows()
    requests = every_request(people)
    assert len(requests) > 30
    for method, path in requests:
        data = {"text": "x"} if path.endswith("/note") else None
        address = f"{path}?profile={who}&job={people.jobs[PRIVATE]}&q=k"
        answer = client.request(method, address, data=data)
        about = f"{method} {address}: {answer.status_code}"
        assert answer.status_code < 500, about
        shown = answer.text.replace("stroke-dasharray", "")  # the score ring, not her name
        assert MARK not in shown and "asha" not in shown, about
        # A new user's pages take no profile from the address
        if who == "asha" and path not in FORMS and not path.startswith("/start"):
            assert answer.status_code == 404, about
        if who != "asha" and str(people.jobs[PRIVATE]) in path.split("/"):
            assert answer.status_code == 404 or "/email/" in path, about
    assert people.ashas_rows() == before


def test_asha_sees_her_own(
    people: People, client: TestClient, sign_in: Callable[[str], None]
) -> None:
    """The same addresses do answer her."""
    sign_in("owner")
    for path in ("/tracker", f"/jobs/{people.jobs[SHARED]}", f"/jobs/{people.jobs[PRIVATE]}"):
        answer = client.get(f"{path}?profile=asha")
        assert answer.status_code == 200 and MARK in answer.text, path
    assert client.get("/?profile=bela").status_code == 404


def test_an_unknown_user_gets_nothing(
    people: People, client: TestClient, sign_in: Callable[[str], None]
) -> None:
    sign_in("nobody")
    answer = client.get("/")
    assert answer.status_code == 403 and MARK not in answer.text
    with pytest.raises(UnknownUser):
        current_person(people.system)


# --- the agent's tools ------------------------------------------------------------------

RATING = {"rating": 1, "note": "x"}
TOOL_RESULTS: dict[str, Any] = {
    "submit_score": {
        **dict.fromkeys(("role_fit", "skills", "experience", "location"), RATING),
        "why": "x",
        "matched_skills": [],
        "missing_skills": [],
    },
    "submit_tailored_output": lines("x"),
    "submit_role_tailored_output": {"status": "ok"},
}


def use_tool(p: People, tool: str, profile: str, job: str) -> dict[str, Any]:
    arguments: dict[str, Any] = {"profile": profile, "posting_id": p.jobs[job]}
    if tool in TOOL_RESULTS:
        arguments |= {"result": TOOL_RESULTS[tool], "agent": "test-agent", "model": "m"}
    if "role" in tool:
        arguments["role"] = "sre"
    if tool == "get_posting":
        del arguments["profile"]
    elif tool in ("get_profile", "get_experience_bank", "list_unscored_postings"):
        del arguments["posting_id"]
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    headers = {"Accept": "application/json, text/event-stream", AGENT_HEADER: "test-agent"}
    app = http_app(create_server(p.system, "test-agent"))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        return client.post("/mcp", json=call, headers=headers).json()["result"]


@pytest.mark.parametrize("tool", sorted(TOOLS))
@pytest.mark.parametrize(("profile", "job"), [("asha", SHARED), ("bela", PRIVATE)])
def test_no_tool_reaches_ashas_data(
    people: People, sign_in: Callable[[str], None], tool: str, profile: str, job: str
) -> None:
    before = people.ashas_rows()
    sign_in("bela")
    answer = use_tool(people, tool, profile, job)
    said = json.dumps(answer)
    assert MARK not in said
    assert people.ashas_rows() == before
    if profile == "asha" and tool != "get_posting":
        assert answer["isError"] and "no such profile" in said and "known: bela" in said
    if job == PRIVATE and tool not in (
        "get_profile",
        "get_experience_bank",
        "list_unscored_postings",
    ):
        assert answer["isError"], said


def test_the_tools_answer_asha(people: People, sign_in: Callable[[str], None]) -> None:
    sign_in("owner")
    assert MARK in json.dumps(use_tool(people, "get_profile", "asha", SHARED))
    assert MARK in json.dumps(use_tool(people, "get_posting", "asha", PRIVATE))


def test_a_helper_takes_only_its_owners_requests(people: People) -> None:
    assert take(people.as_bela, NOW) is None
    task = take(people.as_asha, NOW)
    assert task is not None and task.profile == "asha"
    assert resume_chat.take(people.as_bela, NOW) is None
    assert resume_chat.take(people.as_asha, NOW) is not None


def test_the_agent_of_a_key_is_given_only_that_accounts_data(people: People) -> None:
    """Both ask for a resume for the same job, and Bela's helper has it made with her key."""
    bela, job = people.profiles["bela"], people.jobs[SHARED]
    with Session(people.system) as s:
        s.get_one(Profile, bela).name = "Bela"
        by: dict[str, Any] = {"profile_id": bela, "role": "sre"}
        text_ = {"text": "only-for-bela", "source_file": "x", "content_sha256": "1" * 64}
        s.add(BaseResume(**by, **text_))
        s.add(TailorRequest(**by, posting_id=job, state="waiting", requested_at=NOW))
        s.commit()
    key = new_key(people.system, "bela")
    task = take(whose(people.system, key).engine, NOW)
    assert task is not None and (task.profile, task.posting_id) == ("bela", job)

    app = http_app(
        create_server(people.system, "test-agent"),
        token="t" * 40,
        find_key=lambda sent: find_key(people.system, sent),
    )
    config: Any = mcp_config("test-agent", "http://127.0.0.1:8000", key)
    headers = config["mcpServers"]["jobops"]["headers"] | {
        "Accept": "application/json, text/event-stream"
    }

    def given(client: TestClient, profile: str, part: int) -> str:
        arguments = {"profile": profile, "posting_id": job, "role": "sre", "part": part}
        params = {"name": "get_role_tailoring_task", "arguments": arguments}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        return client.post("/mcp", json=call, headers=headers).text

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        hers = given(client, "bela", 1) + given(client, "bela", 2)
        refused = given(client, "asha", 2)
    assert "only-for-bela" in hers and "Run Kubernetes" in hers and MARK not in hers
    assert "no such profile" in refused and MARK not in refused

    # The chat has no tools: what it is given is written by the helper itself
    ashas = resume_chat.take(people.as_asha, NOW)
    assert ashas is not None
    with pytest.raises(NoResultFound):
        resume_chat.prompt_for(whose(people.system, key).engine, ashas)


# --- the code, without the database's rules ---------------------------------------------


def test_the_code_alone_keeps_them_apart(people: People) -> None:
    """With the engine for everybody, so that the first layer is not carried by the second."""
    everybody, bela = people.system, people.profiles["bela"]
    before = people.ashas_rows()
    assert [p.slug for p in list_profiles(everybody, people.bela)] == ["bela"]
    seen = overview(everybody, bela, NOW)
    assert (seen.suggestions, seen.unmatched, seen.by_job) == ((), (), {})
    for email in people.emails.values():
        job = people.jobs[SHARED]
        assert not accept(everybody, bela, email, job, "interviewing", NOW)
        assert not choose(everybody, bela, email, job)
        assert not ignore(everybody, bela, email, NOW)
    assert people.ashas_rows() == before


# --- the database's rules ---------------------------------------------------------------


def test_every_table_is_sorted(engine: Engine) -> None:
    """A new table has to be named above, and a personal one needs a rule."""
    tables = set(Base.metadata.tables)
    assert tables == PERSONAL | PARTLY_SHARED | SHARED_TABLES | SYSTEM_ONLY
    with engine.connect() as conn:
        guarded = set(conn.scalars(text("SELECT tablename FROM pg_policies")))
        on = set(conn.scalars(text("SELECT relname FROM pg_class WHERE relrowsecurity")))
    assert guarded == on == PERSONAL | PARTLY_SHARED


@pytest.mark.parametrize("table", sorted(PERSONAL))
def test_a_query_that_forgets_whose_rows_finds_only_ones_own(people: People, table: str) -> None:
    with people.as_bela.connect() as conn:
        rows = conn.scalars(text(f"SELECT to_jsonb(t)::text FROM {table} t")).all()  # noqa: S608
    assert not set(rows) & set(people.ashas_rows()[table])
    assert MARK not in "".join(rows)


@pytest.mark.parametrize("table", sorted(PERSONAL - {"app_user"}))
def test_a_change_that_forgets_whose_rows_leaves_the_others(people: People, table: str) -> None:
    before = people.ashas_rows()
    for statement in (f"DELETE FROM {table}", f"UPDATE {table} SET id = -id"):  # noqa: S608
        if table == "job_email_candidate":
            statement = statement.replace("id = -id", "application_id = -1")
        if table == "onboarding":
            statement = statement.replace("id = -id", "user_id = -1")
        try:
            with people.as_bela.begin() as conn:
                assert conn.execute(text(statement)).rowcount >= 0
        except DBAPIError as exc:
            assert "permission denied" in str(exc) or "violates" in str(exc)
        assert people.ashas_rows() == before


def test_nobody_can_write_into_anothers_data(people: People) -> None:
    asha, job = people.profiles["asha"], people.jobs[SHARED]
    with pytest.raises(ProgrammingError, match="row-level security"):
        save_note(people.as_bela, asha, job, "x", NOW)
    with pytest.raises(ProgrammingError, match="row-level security"), Session(people.as_bela) as s:
        s.add(JobEmail(user_id=people.asha, **mail(9, "x")))
        s.commit()


def test_without_a_person_the_role_sees_nothing(people: People) -> None:
    with people.system.begin() as conn:
        conn.execute(text("SET LOCAL ROLE jobops_person"))
        for table in sorted(PERSONAL):
            count = conn.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
            assert count == 0, table


@pytest.mark.parametrize("table", [*sorted(SYSTEM_ONLY), "procrastinate_jobs"])
def test_the_systems_tables_are_out_of_reach(people: People, table: str) -> None:
    with pytest.raises(ProgrammingError, match="permission denied"), people.as_asha.begin() as conn:
        conn.execute(text(f"SELECT 1 FROM {table}"))  # noqa: S608


def test_shared_jobs_cannot_be_changed(people: People) -> None:
    with pytest.raises(ProgrammingError, match="permission denied"), people.as_asha.begin() as conn:
        conn.execute(update(Posting).values(title="x"))


def test_nothing_stays_on_a_connection(people: People) -> None:
    """The pool hands the same connection to the next request."""
    one = create_engine(people.system.url, pool_size=1, max_overflow=0)
    try:
        for user, slugs in ((people.asha, ["asha"]), (people.bela, ["bela"])):
            with Session(engine_for(one, user)) as s:
                assert s.scalars(select(Profile.slug)).all() == slugs
                s.commit()
                assert s.scalars(select(Profile.slug)).all() == slugs  # a new transaction
        with Session(one) as s:
            assert set(s.scalars(select(Profile.slug))) == {"asha", "bela"}
    finally:
        one.dispose()


def test_autocommit_is_refused(people: People) -> None:
    """The rules last for a transaction, so without one they would not apply."""
    loose = people.as_bela.execution_options(isolation_level="AUTOCOMMIT")
    with pytest.raises(RuntimeError, match="autocommit"), loose.connect() as conn:
        conn.execute(text("SELECT 1"))


# --- jobs added by hand -----------------------------------------------------------------


def visible(engine: Engine) -> set[str]:
    with Session(engine) as s:
        return set(s.scalars(select(Posting.title)))


def scored(p: People, title: str) -> set[int]:
    with Session(p.system) as s:
        found = select(Prescore.profile_id).where(Prescore.posting_id == p.jobs[title])
        return set(s.scalars(found))


def test_a_job_added_by_hand_is_its_owners(people: People) -> None:
    assert visible(people.as_asha) == {SHARED, PRIVATE}
    assert visible(people.as_bela) == {SHARED}
    assert scored(people, PRIVATE) == {people.profiles["asha"]}

    # Bela adds the same one: now both have it, each with their own listing only.
    key = add_job(people.system, JobForm.from_values(FORM), NOW, people.bela)
    assert key == people.jobs[PRIVATE]
    assert visible(people.as_bela) == {SHARED, PRIVATE}
    assert scored(people, PRIVATE) == set(people.profiles.values())
    with Session(people.as_bela) as s:
        listings = s.scalars(select(PostingSource.added_by).where(PostingSource.source == "manual"))
        assert listings.all() == [people.bela]
        assert s.get_one(Posting, key).status != "reposted"


def test_a_job_a_board_lists_too_is_shared(people: People) -> None:
    listed = NormalizedPosting(
        source="greenhouse",
        external_id="2",
        company=FORM["company"],
        title=PRIVATE,
        locations=("Pune, India",),
        apply_url="https://boards.example.com/2",
    )
    store_postings(people.system, [listed])
    score_stale(people.system, now=NOW)
    assert visible(people.as_bela) == {SHARED, PRIVATE}
    assert scored(people, PRIVATE) == set(people.profiles.values())


def test_a_job_whose_listing_is_gone_stays_with_those_who_have_a_score(people: People) -> None:
    """A company that changes a job's title moves the listing to a new posting."""
    with Session(people.system) as s:
        s.execute(delete(PostingSource))
        s.commit()
    assert visible(people.as_asha) == {SHARED, PRIVATE}
    assert visible(people.as_bela) == {SHARED}


# --- setting up -------------------------------------------------------------------------


def test_a_profile_file_cannot_take_over_anothers(people: People, tmp_path: Path) -> None:
    before = people.ashas_rows()
    with pytest.raises(ProfileError) as problem:
        sync_profiles(people.system, [tmp_path / "asha.yaml"], "bela")
    assert "is taken" in problem.value.problems[0]
    with pytest.raises(UnknownUser):
        sync_profiles(people.system, [tmp_path / "asha.yaml"], "nobody")
    assert people.ashas_rows() == before


def test_a_mailbox_needs_a_known_user(people: People, sign_in: Callable[[str], None]) -> None:
    sign_in("nobody")
    values = {"jobops_mail_host": "h", "jobops_mail_user": "u", "jobops_mail_password": "p"}
    with pytest.raises(MailboxError, match="no such user"):
        check(people.system, Settings(**values))  # pyright: ignore[reportArgumentType]
