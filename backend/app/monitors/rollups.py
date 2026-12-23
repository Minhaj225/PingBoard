"""Hourly rollups and raw-data retention.

Raw `check_results` grow without bound: one 30-second monitor is ~2,880 rows a
day. Reading a 30-day uptime figure from raw rows means scanning ~86,000 of them
per monitor; reading it from rollups means 720.

The aggregation runs in SQL. The `GROUP BY` here is the one thing worth reading
closely — a wrong grouping produces plausible-looking numbers that are quietly
incorrect, which is far worse than an obvious error.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any, cast

from sqlalchemy import CursorResult, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.monitors import partitions

logger = logging.getLogger(__name__)

# Keep raw rows for this long. Rollups are retained indefinitely, so history
# older than this stays available at hourly resolution.
RAW_RETENTION_DAYS = 30


@dataclass(frozen=True)
class RollupStats:
    hours: int
    monitors: int


# The hourly job and the backfill share this aggregate, so the two can never
# disagree about what a rollup contains.
_AGGREGATE_INTO_ROLLUPS = """
INSERT INTO rollups_hourly (monitor_id, hour, checks, failures, p95_ms)
SELECT
    c.monitor_id,
    date_trunc('hour', c.checked_at, 'UTC')  AS hour,
    count(*)                                 AS checks,
    count(*) FILTER (WHERE NOT c.ok)         AS failures,
    COALESCE(
        percentile_cont(0.95) WITHIN GROUP (ORDER BY c.latency_ms)
            FILTER (WHERE c.latency_ms IS NOT NULL),
        0
    )::int                                   AS p95_ms
FROM check_results c
WHERE c.checked_at >= :start
  AND c.checked_at <  :end
"""

# The INSERT covers exactly one closed hour: rolling up the *current* hour would
# write a partial row that the next run would have to correct.
#
# ON CONFLICT DO UPDATE makes the job idempotent — re-running it for an hour
# that was already rolled up recomputes rather than failing or double-counting,
# which matters because a retry after a crash is normal operation.
_ROLLUP_SQL = text(
    _AGGREGATE_INTO_ROLLUPS
    + """
GROUP BY c.monitor_id, date_trunc('hour', c.checked_at, 'UTC')
ON CONFLICT (monitor_id, hour) DO UPDATE
SET checks   = EXCLUDED.checks,
    failures = EXCLUDED.failures,
    p95_ms   = EXCLUDED.p95_ms
"""
)

# Inserts only, never updates. Raw rows for an hour that already has a rollup may
# be incomplete (row-by-row pruning could stop part-way through an hour), and
# recomputing from them would replace a correct rollup with a smaller one.
_BACKFILL_SQL = text(
    _AGGREGATE_INTO_ROLLUPS  # noqa: S608 - both halves are constants
    + """
  AND NOT EXISTS (
      SELECT 1 FROM rollups_hourly r
      WHERE r.monitor_id = c.monitor_id
        AND r.hour = date_trunc('hour', c.checked_at, 'UTC')
  )
GROUP BY c.monitor_id, date_trunc('hour', c.checked_at, 'UTC')
ON CONFLICT (monitor_id, hour) DO NOTHING
"""
)

_MISSING_ROLLUPS_SQL = text("""
SELECT count(*)
FROM (
    SELECT DISTINCT monitor_id, date_trunc('hour', checked_at, 'UTC') AS hour
    FROM check_results
    WHERE checked_at >= :start
      AND checked_at <  :end
) raw
WHERE NOT EXISTS (
    SELECT 1 FROM rollups_hourly r
    WHERE r.monitor_id = raw.monitor_id AND r.hour = raw.hour
)
""")


async def rollup_hour(db: AsyncSession, *, hour_start: datetime) -> int:
    """Aggregate one closed hour. Returns the number of rows written."""
    # `rowcount` is only defined on a CursorResult, which is what a DML
    # statement returns; the cast tells the type checker that.
    result = cast(
        CursorResult[Any],
        await db.execute(
            _ROLLUP_SQL, {"start": hour_start, "end": hour_start + timedelta(hours=1)}
        ),
    )
    await db.commit()
    return result.rowcount or 0


def previous_hour(now: datetime) -> datetime:
    """The most recent *complete* hour boundary."""
    return now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


async def backfill_missing_rollups(db: AsyncSession, *, start: datetime, end: datetime) -> int:
    """Summarise closed hours in `[start, end)` that have no rollup yet.

    The hourly job only ever looks at the previous hour, so an hour it missed
    (worker down, job failed) stays missing until this runs. Returns the number
    of rollups written.
    """
    open_hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    result = cast(
        CursorResult[Any],
        await db.execute(_BACKFILL_SQL, {"start": start, "end": min(end, open_hour)}),
    )
    await db.commit()
    return result.rowcount or 0


async def drop_expired_partitions(
    db: AsyncSession, *, older_than_days: int = RAW_RETENTION_DAYS
) -> list[date]:
    """Drop each daily partition that lies entirely outside the retention window.

    A partition is dropped only once every (monitor, hour) in it has a rollup, so
    retention can never destroy history that was not summarised first. One that
    cannot be summarised or locked is logged and left for the next run.
    """
    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    days = await partitions.list_partitions(db)
    await db.commit()

    dropped: list[date] = []
    for day in sorted(days):
        start = partitions.day_start(day)
        end = start + timedelta(days=1)
        if end > cutoff:
            break

        await backfill_missing_rollups(db, start=start, end=end)
        try:
            missing = await partitions.with_lock_retry(
                db, partial(_drop_if_rolled_up, db, day, start, end)
            )
        except DBAPIError as exc:
            if not partitions.is_lock_failure(exc):
                raise
            logger.error("could not lock expired partition; skipping", extra={"day": str(day)})
            continue

        if missing:
            logger.error(
                "expired partition has hours without a rollup; skipping",
                extra={"day": str(day), "missing_rollups": missing},
            )
            continue
        dropped.append(day)

    if dropped:
        logger.info("dropped expired partitions", extra={"days": [str(day) for day in dropped]})
    return dropped


async def _drop_if_rolled_up(db: AsyncSession, day: date, start: datetime, end: datetime) -> int:
    """Drop one partition, or return how many rollups it is still missing.

    The check and the drop share a transaction and the lock is taken first, so no
    row can arrive in between.
    """
    await db.execute(text("LOCK TABLE ONLY check_results IN ACCESS EXCLUSIVE MODE"))
    missing = int(await db.scalar(_MISSING_ROLLUPS_SQL, {"start": start, "end": end}) or 0)
    if not missing:
        await db.execute(text(f"DROP TABLE {partitions.partition_name(day)}"))
    return missing


# Reading uptime from rollups instead of raw rows. Falls back to the raw table
# only for the portion of the window the rollups do not cover yet (the current,
# still-open hour).
_ROLLUP_UPTIME_SQL = text("""
WITH rolled AS (
    SELECT
        COALESCE(sum(checks), 0)   AS checks,
        COALESCE(sum(failures), 0) AS failures,
        COALESCE(max(p95_ms), 0)   AS p95_ms
    FROM rollups_hourly
    WHERE monitor_id = :monitor_id
      -- Cast explicitly: asyncpg sends bind parameters untyped, and
      -- date_trunc is overloaded, so Postgres cannot pick an overload.
      AND hour >= date_trunc('hour', CAST(:since AS timestamptz))
      AND hour <  date_trunc('hour', now())
),
live AS (
    SELECT
        count(*)                       AS checks,
        count(*) FILTER (WHERE NOT ok) AS failures,
        COALESCE(
            percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                FILTER (WHERE latency_ms IS NOT NULL),
            0
        )::int AS p95_ms
    FROM check_results
    WHERE monitor_id = :monitor_id
      AND checked_at >= date_trunc('hour', now())
)
SELECT
    rolled.checks + live.checks     AS checks,
    rolled.failures + live.failures AS failures,
    -- Counts recombine exactly; percentiles do not. The true p95 over a window
    -- cannot be recovered from per-hour p95s, so this reports the worst hour's
    -- p95 — a deliberately conservative over-estimate rather than a figure that
    -- looks exact and is quietly wrong. Query the raw table for a true p95
    -- within the retention window.
    greatest(rolled.p95_ms, live.p95_ms) AS p95_ms
FROM rolled, live
""")


@dataclass(frozen=True)
class UptimeFromRollups:
    checks: int
    failures: int
    p95_ms: int
    source: str = "rollups"

    @property
    def uptime_pct(self) -> float:
        if self.checks == 0:
            return 0.0
        return round(100.0 * (self.checks - self.failures) / self.checks, 3)


async def uptime_from_rollups(
    db: AsyncSession, monitor_id: object, *, since: datetime
) -> UptimeFromRollups:
    row = (await db.execute(_ROLLUP_UPTIME_SQL, {"monitor_id": monitor_id, "since": since})).one()
    return UptimeFromRollups(
        checks=int(row.checks or 0),
        failures=int(row.failures or 0),
        p95_ms=int(row.p95_ms or 0),
    )
