"""Agent scores (JOB-43): the result format, what is stored, and what still needs a score."""

from __future__ import annotations

import json
from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.metrics import CallbackOptions
from sqlalchemy import Engine, create_engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import AgentScore, ExperienceEntry, Posting, Profile
from jobops.llm import Author, LLMBackend, ResultRejected, UnknownTask, make_backend
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.scoring.agent import ScoreJob
from jobops.scoring.backlog import MAX_AGE_S, backlog_callback, count_backlog
from jobops.scoring.prescore import score_stale

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
AUTHOR = Author(agent="test-agent", model="test-model")
GOOD: dict[str, Any] = {
    "role_fit": {"rating": 90, "note": "SRE work"},
    "skills": {"rating": 80, "note": "Kubernetes yes, Go no"},
    "experience": {"rating": 100, "note": "1-3 years fits"},
    "location": {"rating": 100, "note": "Hyderabad, hybrid"},
    "why": "  A junior SRE role on the stack you know.  ",
    "matched_skills": ["Kubernetes", "Python"],
    "missing_skills": ["Go"],
}


def posting(external_id: str, title: str, **overrides: object) -> NormalizedPosting:
    fields: dict[str, object] = {
        "source": "greenhouse",
        "external_id": external_id,
        "company": "Example Corp",
        "title": title,
        "locations": ("Hyderabad, India",),
        "work_mode": "hybrid",
        "experience_min": 1.0,
        "experience_max": 3.0,
        "skills": ("Kubernetes", "Python"),
        "description_text": f"We need a {title}.",
        "apply_url": f"https://boards.example.com/{external_id}",
        "posted_at": NOW - timedelta(days=1),
    }
    fields.update(overrides)
    return NormalizedPosting.model_validate(fields)


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    """The example profile and three pre-scored postings."""

    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(Posting))
            s.execute(delete(Profile))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    store_postings(
        engine,
        [
            posting("1", "Site Reliability Engineer"),
            posting("2", "Principal Software Engineer", experience_min=12.0, experience_max=None),
            posting("3", "Account Executive", skills=()),
        ],
    )
    score_stale(engine, now=NOW)
    yield engine
    wipe()


def backend(engine: Engine) -> LLMBackend:
    return make_backend([ScoreJob(engine, "example", clock=lambda: NOW)])


def titles(engine: Engine, limit: int = 10) -> list[str]:
    """Titles of the postings still to score, in order."""
    with Session(engine) as s:
        return [
            s.get_one(Posting, int(key)).title for key in backend(engine).pending("score", limit)
        ]


def score_best(engine: Engine, payload: object = None) -> str:
    key = backend(engine).pending("score", 1)[0]
    backend(engine).accept("score", key, GOOD if payload is None else payload, AUTHOR)
    return key


def test_a_score_is_stored_with_points_reasons_and_author(db: Engine) -> None:
    key = score_best(db)
    with Session(db) as s:
        row = s.scalars(select(AgentScore)).one()
        assert row.posting_id == int(key)
        # weights 30/30/20/15/5; freshness comes from the rule (posted yesterday)
        assert (row.role_fit, row.skills, row.experience) == (27.0, 24.0, 20.0)
        assert (row.location, row.freshness, row.total) == (15.0, 5.0, 91.0)
        assert row.why == "A junior SRE role on the stack you know."
        assert (row.matched_skills, row.missing_skills) == (["Kubernetes", "Python"], ["Go"])
        assert row.details["skills"] == {"rating": 80, "note": "Kubernetes yes, Go no"}
        assert row.details["freshness"] == {"rating": 100, "note": "posted 1 days ago"}
        assert (row.agent, row.model, row.scored_at) == ("test-agent", "test-model", NOW)


@pytest.mark.parametrize(
    ("path", "value", "problem"),
    [
        (("skills", "rating"), 145, "skills.rating: Input should be less than or equal to 100"),
        (("skills", "rating"), "high", "skills.rating: Input should be a valid integer"),
        (("skills", "note"), " ", "skills.note: String should have at least 1 character"),
        (("location",), None, "location: Input should be a valid dictionary"),
        (("why",), "", "why: String should have at least 1 character"),
        (("missing_skills",), ["python"], "result: Value error, both matched and missing: Python"),
        (("total",), 98, "total: Extra inputs are not permitted"),
    ],
)
def test_a_malformed_score_is_rejected_and_not_saved(
    db: Engine, path: tuple[str, ...], value: object, problem: str
) -> None:
    payload = deepcopy(GOOD)
    target = payload
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value

    with pytest.raises(ResultRejected) as err:
        score_best(db, payload)

    assert any(p.startswith(problem) for p in err.value.problems), err.value.problems
    with Session(db) as s:
        assert s.scalar(select(func.count()).select_from(AgentScore)) == 0


def test_a_missing_field_is_named(db: Engine) -> None:
    with pytest.raises(ResultRejected, match="why: Field required"):
        score_best(db, {k: v for k, v in GOOD.items() if k != "why"})


def test_pending_is_best_first_and_skips_what_is_scored(db: Engine) -> None:
    assert titles(db) == [
        "Site Reliability Engineer",
        "Principal Software Engineer",
        "Account Executive",
    ]
    score_best(db)
    assert titles(db, 1) == ["Principal Software Engineer"]


def test_closed_postings_are_neither_offered_nor_scored(db: Engine) -> None:
    key = backend(db).pending("score", 1)[0]
    with Session(db) as s:
        s.execute(update(Posting).where(Posting.id == int(key)).values(status="closed"))
        s.commit()
    assert "Site Reliability Engineer" not in titles(db)
    with pytest.raises(UnknownTask, match="no open posting"):
        backend(db).accept("score", key, GOOD, AUTHOR)


@pytest.mark.parametrize("what", ["posting", "bank", "weights"])
def test_a_change_puts_the_posting_back(db: Engine, what: str) -> None:
    key = score_best(db)
    assert len(titles(db)) == 2
    with Session(db) as s:
        if what == "posting":
            s.execute(
                update(Posting).where(Posting.id == int(key)).values(description_text="Now remote.")
            )
        elif what == "bank":
            s.execute(update(ExperienceEntry).values(text="Something else"))
        else:
            weights = {
                "role_fit": 40, "skills": 20, "experience": 20, "location": 15, "freshness": 5
            }  # fmt: skip
            s.execute(update(Profile).values(weights=weights))
        s.commit()
    assert titles(db, 1) == ["Site Reliability Engineer"]


def test_unrelated_changes_do_not_ask_for_a_new_score(db: Engine) -> None:
    score_best(db)
    with Session(db) as s:  # what every ingest run or a comment in the profile file does
        s.execute(update(Posting).values(status="updated", last_seen_at=NOW, posted_at=NOW))
        s.execute(update(Profile).values(content_sha256="0" * 64, name="Someone Else"))
        s.commit()
    assert "Site Reliability Engineer" not in titles(db)


def test_scoring_again_replaces_the_score(db: Engine) -> None:
    key = score_best(db)
    backend(db).accept("score", key, {**GOOD, "why": "Second look."}, Author("other", "bigger"))
    with Session(db) as s:
        row = s.scalars(select(AgentScore)).one()
        assert (row.why, row.agent, row.model) == ("Second look.", "other", "bigger")


def test_the_task_has_what_scoring_needs_and_no_personal_details(db: Engine) -> None:
    key = backend(db).pending("score", 1)[0]
    task = backend(db).task("score", key)

    assert task.context["posting"]["description"] == "We need a Site Reliability Engineer."
    assert task.context["profile"]["target_roles"]
    assert task.context["experience_bank"]
    assert set(task.result_schema["required"]) == set(GOOD)

    sent = json.dumps(task.context)  # also: it is plain JSON
    with Session(db) as s:
        profile = s.scalars(select(Profile)).one()
        employers = {
            e.details["company"] for e in s.scalars(select(ExperienceEntry)) if e.kind == "role"
        }
    assert employers
    for private in (profile.name, profile.resume_path, *employers - {"Example Corp"}):
        assert not private or json.dumps(private)[1:-1] not in sent


@pytest.mark.parametrize("key", ["999999", "abc", "-1", "1; DROP", "9" * 40, ""])
def test_an_unknown_posting(db: Engine, key: str) -> None:
    with pytest.raises(UnknownTask, match="no open posting"):
        backend(db).task("score", key)


def test_an_unknown_profile(db: Engine) -> None:
    with pytest.raises(UnknownTask, match="no such profile: 'nobody'; known: example"):
        make_backend([ScoreJob(db, "nobody")]).pending("score", 1)


def test_retention_deletes_the_score_with_its_posting(db: Engine) -> None:
    key = score_best(db)
    with Session(db) as s:
        s.execute(
            update(Posting)
            .where(Posting.id == int(key))
            .values(status="closed", closed_at=NOW - timedelta(days=30))
        )
        s.commit()
    report = purge(db, days=14, now=NOW)
    assert (report.postings, report.kept_tracked) == (1, 0)
    with Session(db) as s:
        assert s.scalar(select(func.count()).select_from(AgentScore)) == 0


# --- the backlog metric (JOB-44) --------------------------------------------------------


def test_the_backlog_counts_what_waits_for_a_score(db: Engine) -> None:
    assert count_backlog(db, NOW) == {"example": 3}
    key = score_best(db)
    assert count_backlog(db, NOW) == {"example": 2}
    with Session(db) as s:  # a changed posting waits again, a closed one does not
        s.get_one(Posting, int(key)).description_text = "Now with Go."
        s.commit()
    assert count_backlog(db, NOW) == {"example": 3}
    with Session(db) as s:
        s.get_one(Posting, int(key)).status = "closed"
        s.commit()
    assert count_backlog(db, NOW) == {"example": 2}


def test_the_backlog_gauge_counts_again_only_after_a_while(db: Engine) -> None:
    now = [1000.0]
    observe = backlog_callback(db, clock=lambda: now[0], now=lambda: NOW)

    def read() -> list[tuple[int | float, object]]:
        return [(o.value, o.attributes) for o in observe(CallbackOptions())]

    assert read() == [(3, {"profile": "example"})]
    score_best(db)
    now[0] += MAX_AGE_S - 1
    assert read() == [(3, {"profile": "example"})]
    now[0] += 1
    assert read() == [(2, {"profile": "example"})]


def test_the_backlog_gauge_survives_a_database_that_is_down() -> None:
    down = create_engine(
        "postgresql+psycopg://x:x@127.0.0.1:1/x", connect_args={"connect_timeout": 2}
    )
    assert list(backlog_callback(down)(CallbackOptions())) == []


def test_an_old_posting_is_not_offered_or_counted(db: Engine) -> None:
    best, *rest = backend(db).pending("score", 10)
    with Session(db) as s:
        s.get_one(Posting, int(best)).posted_at = NOW - timedelta(days=61)
        s.commit()
    assert backend(db).pending("score", 10) == rest
    assert count_backlog(db, NOW) == {"example": len(rest)}
