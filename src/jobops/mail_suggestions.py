"""What to do about a company's email: the person decides (JOB-120).

``overview`` lists what waits for an answer, and ``accept``, ``ignore`` and ``choose`` are the
answers. Nothing else here changes a stage, and ``accept`` does so through
``jobops.tracker.change_stage``, so the history stays complete and says it was an email.

An answered email does not come back. One that would change nothing needs no answer: it is
only listed with its job. An acknowledgement that fits several jobs is listed with none of them
(JOB-149), but with the emails that fit no job.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast

from sqlalchemy import ColumnElement, Engine, delete, exists, select
from sqlalchemy.orm import Session

from jobops.db.models import Application, JobEmail, JobEmailCandidate, Posting, Profile
from jobops.mail_meaning import LEADS_TO, Kind, suggest
from jobops.tracker import Stage, change_stage

#: The list of emails that fit no job stays short.
UNMATCHED_DAYS = timedelta(days=30)
MAX_UNMATCHED = 10


@dataclass(frozen=True)
class Mail:
    """An email as the page shows it. ``sender`` and ``subject`` were written by a stranger."""

    id: int
    sender: str
    subject: str
    received_at: datetime
    kind: Kind


@dataclass(frozen=True)
class MailJob:
    posting_id: int
    title: str
    company: str


@dataclass(frozen=True)
class Suggestion:
    """An email that waits for an answer. With several ``jobs`` the person chooses one first;
    ``to`` is None then, and for an email whose meaning is unclear."""

    mail: Mail
    jobs: tuple[MailJob, ...]
    to: Stage | None


@dataclass(frozen=True)
class Overview:
    suggestions: tuple[Suggestion, ...]
    unmatched: tuple[Mail, ...]
    by_job: dict[int, list[Mail]]  # posting id -> the emails to list with that job


def overview(engine: Engine, profile_id: int, now: datetime) -> Overview:
    with Session(engine) as s:
        rows = s.execute(
            select(JobEmail, Application, Posting.title, Posting.company_name)
            .join(JobEmailCandidate, JobEmailCandidate.job_email_id == JobEmail.id)
            .join(Application, Application.id == JobEmailCandidate.application_id)
            .join(Posting, Posting.id == Application.posting_id)
            .where(
                Application.profile_id == profile_id,
                _own_mail(profile_id),
                JobEmail.kind.is_not(None),
            )
            .order_by(JobEmail.received_at.desc(), JobEmail.id.desc(), Application.id)
        ).all()
        unmatched = s.scalars(
            select(JobEmail)
            .where(
                _own_mail(profile_id),
                JobEmail.kind != "other",
                JobEmail.answered_at.is_(None),
                JobEmail.received_at > now - UNMATCHED_DAYS,
                ~exists().where(JobEmailCandidate.job_email_id == JobEmail.id),
            )
            .order_by(JobEmail.received_at.desc(), JobEmail.id.desc())
            .limit(MAX_UNMATCHED)
        ).all()

        emails: dict[int, JobEmail] = {}
        about: dict[int, list[tuple[Application, MailJob]]] = defaultdict(list)
        for email, app, title, company in rows:
            emails[email.id] = email
            about[email.id].append((app, MailJob(app.posting_id, title, company)))

        suggestions: list[Suggestion] = []
        by_job: dict[int, list[Mail]] = defaultdict(list)
        loose = [_mail(e) for e in unmatched]
        for id_, found in about.items():
            email, mail = emails[id_], _mail(emails[id_])
            stages: list[Stage | None] = [_next(email, app) for app, _ in found]
            if len(found) == 1:
                by_job[found[0][1].posting_id].append(mail)
            elif mail.kind == "received":  # changes nothing, so there is no choice to make
                if email.answered_at is None and email.received_at > now - UNMATCHED_DAYS:
                    loose.append(mail)
                continue
            if email.answered_at is None and (any(stages) or mail.kind == "unclear"):
                to = stages[0] if len(found) == 1 else None
                suggestions.append(Suggestion(mail, tuple(job for _, job in found), to))
        loose.sort(key=lambda m: (m.received_at, m.id), reverse=True)
        return Overview(tuple(suggestions), tuple(loose[:MAX_UNMATCHED]), dict(by_job))


def accept(
    engine: Engine, profile_id: int, email_id: int, posting_id: int, to: Stage, now: datetime
) -> bool:
    """Move the job to ``to``, the stage the person saw. False when that is no longer what the
    email suggests, for example from an old tab; nothing changes then."""
    with Session(engine) as s:
        email = _waiting(s, email_id, profile_id)
        apps = _about(s, email_id, profile_id)
        if email is None or len(apps) != 1 or apps[0].posting_id != posting_id:
            return False
        if _next(email, apps[0]) != to:
            return False
        if not change_stage(s, profile_id, posting_id, to, now, job_email_id=email_id):
            return False
        email.answered_at = now
        s.commit()
        return True


def ignore(engine: Engine, profile_id: int, email_id: int, now: datetime) -> bool:
    """Put an email away for good. False when it is answered already or another profile's."""
    with Session(engine) as s:
        email = _waiting(s, email_id, profile_id)
        if email is None or (_matched(s, email_id) and not _about(s, email_id, profile_id)):
            return False
        email.answered_at = now
        s.commit()
        return True


def choose(engine: Engine, profile_id: int, email_id: int, posting_id: int) -> bool:
    """The email is about this one of its possible jobs."""
    with Session(engine) as s:
        email = _waiting(s, email_id, profile_id)
        app = next((a for a in _about(s, email_id, profile_id) if a.posting_id == posting_id), None)
        if email is None or app is None:
            return False
        s.execute(
            delete(JobEmailCandidate).where(
                JobEmailCandidate.job_email_id == email_id,
                JobEmailCandidate.application_id != app.id,
            )
        )
        s.commit()
        return True


def _mail(email: JobEmail) -> Mail:
    kind = cast("Kind", email.kind)
    return Mail(email.id, email.sender, email.subject, email.received_at, kind)


def _next(email: JobEmail, app: Application) -> Stage | None:
    """The stage this email suggests for the application, if any. For one that ended, an email
    from before the end is old news; a later one may open it again."""
    stage = cast("Stage", app.state)
    if stage in ("rejected", "withdrawn") and email.received_at <= app.changed_at:
        return None
    return suggest(email.kind, stage) if email.kind in LEADS_TO else None


def _own_mail(profile_id: int) -> ColumnElement[bool]:
    """Emails from the mailbox of the profile's user."""
    owner = select(Profile.user_id).where(Profile.id == profile_id)
    return JobEmail.user_id == owner.scalar_subquery()


def _waiting(s: Session, email_id: int, profile_id: int) -> JobEmail | None:
    """The email if it has no answer yet, locked so that two clicks follow each other."""
    return s.scalars(
        select(JobEmail)
        .where(JobEmail.id == email_id, JobEmail.answered_at.is_(None), _own_mail(profile_id))
        .with_for_update()
    ).one_or_none()


def _matched(s: Session, email_id: int) -> bool:
    found = select(exists().where(JobEmailCandidate.job_email_id == email_id))
    return bool(s.scalar(found))


def _about(s: Session, email_id: int, profile_id: int) -> list[Application]:
    return list(
        s.scalars(
            select(Application)
            .join(JobEmailCandidate, JobEmailCandidate.application_id == Application.id)
            .where(JobEmailCandidate.job_email_id == email_id, Application.profile_id == profile_id)
            .order_by(Application.id)
        )
    )
