"""Daily partitions of `check_results`: naming, discovery and creation.

Each partition holds one UTC day. There is deliberately no DEFAULT partition, so
a check whose day has no partition fails to insert. That is why partitions are
created a week ahead and why a short runway is logged as an error.

Table names cannot be bind parameters. Every name used in DDL here is rendered
from a `date`, never from a string that came from outside this module.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PARTITION_DAYS_AHEAD = 7

# DDL waits for running queries, and every later query queues behind it. Giving
# up quickly and trying again keeps a slow report from stalling all checks.
LOCK_TIMEOUT_MS = 2000
LOCK_ATTEMPTS = 5
LOCK_RETRY_DELAY_S = 1.0

# SQLSTATEs for lock_not_available and deadlock_detected.
_RETRYABLE = frozenset({"55P03", "40P01"})

# Arbitrary, but must be the same in every worker.
_ADVISORY_LOCK_KEY = 7_201_640_001

_NAME = re.compile(r"check_results_p([0-9]{8})")


def partition_name(day: date) -> str:
    return f"check_results_p{day:%Y%m%d}"


def parse_partition_name(name: str) -> date | None:
    """The day a partition name stands for, or None if it is not one of ours."""
    match = _NAME.fullmatch(name)
    if match is None:
        return None
    try:
        return datetime.strptime(match[1], "%Y%m%d").replace(tzinfo=UTC).date()
    except ValueError:
        return None


def day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def _bounds(day: date) -> str:
    """Partition bounds, written exactly as PostgreSQL prints them in UTC."""
    end = day + timedelta(days=1)
    return f"FOR VALUES FROM ('{day} 00:00:00+00') TO ('{end} 00:00:00+00')"


async def list_partitions(db: AsyncSession) -> set[date]:
    """Days that have a partition.

    A child whose name and bounds disagree is logged and left out, so nothing
    downstream can drop a table on the strength of its name alone.
    """
    # Bounds are printed in the session's timezone.
    await db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    rows = await db.execute(
        text("""
            SELECT c.relname AS name, pg_get_expr(c.relpartbound, c.oid) AS bounds
            FROM pg_inherits i
            JOIN pg_class c ON c.oid = i.inhrelid
            WHERE i.inhparent = 'check_results'::regclass
        """)
    )
    days = set()
    for name, bounds in rows:
        day = parse_partition_name(name)
        if day is None or bounds != _bounds(day):
            logger.error(
                "ignoring unexpected partition of check_results",
                extra={"partition": name, "bounds": bounds},
            )
            continue
        days.add(day)
    return days


async def create_partitions(db: AsyncSession, *, start: date, end: date) -> list[date]:
    """Create the missing partitions from `start` to `end` inclusive.

    Runs in the caller's transaction. The advisory lock makes concurrent workers
    take turns, so the second one sees the first one's partitions.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": _ADVISORY_LOCK_KEY}
    )
    existing = await list_partitions(db)
    wanted = (start + timedelta(days=n) for n in range((end - start).days + 1))
    created = [day for day in wanted if day not in existing]

    for day in created:
        name = partition_name(day)
        # ATTACH rather than CREATE ... PARTITION OF: the latter takes ACCESS
        # EXCLUSIVE on check_results, while ATTACH lets checks keep flowing. It
        # also adds the parent's primary key, index and foreign key.
        await db.execute(text(f"CREATE TABLE {name} (LIKE check_results INCLUDING DEFAULTS)"))
        await db.execute(text(f"ALTER TABLE check_results ATTACH PARTITION {name} {_bounds(day)}"))
    return created


async def with_lock_retry[T](db: AsyncSession, operation: Callable[[], Awaitable[T]]) -> T:
    """Run `operation` in its own transaction, retrying if a lock is not free.

    Raises the last error once every attempt has been used.
    """
    for attempt in range(1, LOCK_ATTEMPTS + 1):
        try:
            await db.execute(
                text("SELECT set_config('lock_timeout', :timeout, true)"),
                {"timeout": f"{LOCK_TIMEOUT_MS}ms"},
            )
            result = await operation()
            await db.commit()
            return result
        except DBAPIError as exc:
            await db.rollback()
            if not is_lock_failure(exc) or attempt == LOCK_ATTEMPTS:
                raise
            logger.warning("check_results is locked; retrying", extra={"attempt": attempt})
            await asyncio.sleep(LOCK_RETRY_DELAY_S * attempt)
    raise AssertionError("unreachable")


def is_lock_failure(exc: DBAPIError) -> bool:
    return getattr(exc.orig, "sqlstate", None) in _RETRYABLE


async def ensure_partitions(
    db: AsyncSession, *, days_ahead: int = PARTITION_DAYS_AHEAD, today: date | None = None
) -> list[date]:
    """Make sure today and the next `days_ahead` days can accept checks.

    Safe to call repeatedly and from several workers. Returns the days created.
    """
    today = today or datetime.now(UTC).date()
    end = today + timedelta(days=days_ahead)

    created: list[date] = []
    try:
        created = await with_lock_retry(db, lambda: create_partitions(db, start=today, end=end))
    except DBAPIError as exc:
        if not is_lock_failure(exc):
            raise
        logger.warning("could not lock check_results to create partitions")

    # Checked separately from creation, against what is really there.
    existing = await list_partitions(db)
    await db.commit()
    missing = [
        str(day)
        for day in (today + timedelta(days=n) for n in range(days_ahead + 1))
        if day not in existing
    ]
    if missing:
        logger.error(
            "check_results partition runway is short; checks will fail on the missing days",
            extra={"missing_days": missing},
        )
    if created:
        logger.info("created partitions", extra={"days": [str(day) for day in created]})
    return created
