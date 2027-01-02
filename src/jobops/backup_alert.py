"""Tell the admin when the database was not backed up (JOB-169).

``jobops.backup`` notes the result of every backup in ``backup_run``. Every day at 07:00 the worker
looks at it, and emails each admin when the last backup failed, or when none worked in the last
``MAX_AGE``. The second also finds a nightly job that never started and so reported nothing. The
email comes every day until a backup works again.

A database that was never backed up is no alert: backups are not in use there. Without
``JOBOPS_SMTP_*`` or an admin with an address, the alert is only a line in the log. Nothing here
can tell that the server itself is down.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from jobops.db.models import BackupRun, User
from jobops.outbox import Mail, send
from jobops.settings import get_settings

log = logging.getLogger(__name__)
MAX_AGE = timedelta(hours=24)
MAX_PROBLEM = 500


class AlertNotSent(Exception):
    """The worker tries again."""


def record(engine: Engine, now: datetime, problem: str | None = None) -> None:
    """Note a backup that worked, or the ``problem`` of one that did not."""
    with Session(engine) as s:
        s.add(BackupRun(at=now, problem=problem[:MAX_PROBLEM] if problem else None))
        s.commit()


def find_problem(engine: Engine, now: datetime) -> str | None:
    """What is wrong with the backups, as the text of an email; None when they are fine."""
    with Session(engine) as s:
        last = s.scalars(select(BackupRun).order_by(BackupRun.at.desc()).limit(1)).first()
        good = s.scalar(select(func.max(BackupRun.at)).where(BackupRun.problem.is_(None)))
    if last is None:
        return None
    if last.problem:
        what = f"The last backup of the JobOps database failed: {last.problem}"
    elif now - last.at > MAX_AGE:
        what = "The JobOps database was not backed up in the last 24 hours. The job did not finish."
    else:
        return None
    zone = get_settings().jobops_timezone
    since = f"{good.astimezone(zone):%d %B %Y, %H:%M}" if good else "never"
    return (
        f"{what}\n\nLast backup that worked: {since}\n"
        "Older copies are not deleted until a backup works again.\n\n"
        "On the server, look at the end of backups/backup.log and run: make backup\n"
        "Help: docs/runbooks/backup.md\n"
    )


def check_backups(engine: Engine, now: datetime) -> int:
    """Email the admins if something is wrong. Returns how many emails were sent."""
    text = find_problem(engine, now)
    if text is None:
        return 0
    log.error("the database is not backed up: %s", text.partition("\n")[0])
    with Session(engine) as s:
        admins = s.scalars(select(User.email).where(User.is_admin, User.email.is_not(None))).all()
    if not get_settings().password_sign_in_on or not admins:
        log.warning("nobody was told: that needs JOBOPS_SMTP_* and an admin with an address")
        return 0
    sent = [send(Mail(to, "JobOps: the backup failed", text)) for to in admins if to]
    if not any(sent):
        raise AlertNotSent
    return sum(sent)
