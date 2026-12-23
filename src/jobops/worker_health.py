"""Docker health check of the worker, which serves no HTTP (JOB-93).

    python -m jobops.worker_health

A running worker writes a heartbeat to the database every 10 seconds. It is healthy while one
is recent, so a worker that hangs or lost the database shows as unhealthy.
"""

from __future__ import annotations

import sys

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

#: Storing a large job board can hold up the heartbeat for a while, so this allows a gap.
MAX_AGE_S = 120


def heartbeat_age(engine: Engine) -> float | None:
    """Seconds since the last heartbeat of any worker; None if there is no worker."""
    with engine.connect() as conn:
        age = conn.scalar(
            text(
                "SELECT extract(epoch FROM now() - max(last_heartbeat)) FROM procrastinate_workers"
            )
        )
    return None if age is None else float(age)


def check(engine: Engine) -> str | None:
    """What is wrong, or None when the worker is healthy."""
    try:
        age = heartbeat_age(engine)
    except SQLAlchemyError as err:
        return f"database: {type(err).__name__}"
    if age is None:
        return "no worker is running"
    return f"last heartbeat {age:.0f} s ago" if age > MAX_AGE_S else None


def main() -> None:
    from jobops.db import make_engine

    problem = check(make_engine())
    if problem:
        sys.exit(f"unhealthy: {problem}")
    print("healthy")


if __name__ == "__main__":
    main()
