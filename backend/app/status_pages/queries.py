"""Uptime aggregation.

These run in the database rather than in Python: a 90-day window is about 2,160
hourly rows per monitor, and only 90 numbers need to leave the database.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_UPTIME_DAYS = 90


@dataclass(frozen=True)
class DailyUptime:
    day: date
    checks: int
    failures: int

    @property
    def uptime_pct(self) -> float:
        if self.checks == 0:
            return 0.0
        return round(100.0 * (self.checks - self.failures) / self.checks, 2)

    @property
    def state(self) -> str:
        """A day's colour band: no data, clean, degraded, or bad."""
        if self.checks == 0:
            return "no_data"
        if self.failures == 0:
            return "up"
        return "degraded" if self.uptime_pct >= 95 else "down"


# Raw rows are kept for only `RAW_RETENTION_DAYS`, so a 90-day window has to come
# from rollups. Raw rows fill in the open hour and any hour the rollup job missed.
#
# Every hour has exactly one source, which is what rules out double counting: raw
# rows are read only where `rolled` has no row. The rollup wins when both exist,
# because the raw rows for that hour may already be partly pruned.
#
# `days` lists the full window so that a day with no checks renders as a gap
# instead of vanishing and silently compressing the bar chart.
#
# The arithmetic is done on UTC wall-clock time, so neither the session timezone
# nor a DST change can move a day boundary.
_DAILY_UPTIME_SQL = text("""
WITH bounds AS (
    SELECT
        today - make_interval(days => :days - 1)      AS first_day,
        today                                         AS last_day,
        date_trunc('hour', now() AT TIME ZONE 'UTC')  AS open_hour
    FROM (SELECT date_trunc('day', now() AT TIME ZONE 'UTC') AS today) t
),
days AS (
    SELECT generate_series(first_day, last_day, interval '1 day')::date AS day
    FROM bounds
),
rolled AS (
    SELECT r.hour AT TIME ZONE 'UTC' AS hour, r.checks, r.failures
    FROM bounds, rollups_hourly r
    WHERE r.monitor_id = :monitor_id
      AND r.hour >= bounds.first_day AT TIME ZONE 'UTC'
      AND r.hour <  bounds.open_hour AT TIME ZONE 'UTC'
),
unrolled AS (
    SELECT h.hour
    FROM bounds, generate_series(first_day, open_hour, interval '1 hour') AS h(hour)
    WHERE NOT EXISTS (SELECT 1 FROM rolled WHERE rolled.hour = h.hour)
),
hourly AS (
    SELECT hour, checks, failures FROM rolled
    UNION ALL
    -- One short index range per missing hour, not a scan of every raw row.
    SELECT unrolled.hour, raw.checks, raw.failures
    FROM unrolled
    CROSS JOIN LATERAL (
        SELECT count(*) AS checks, count(*) FILTER (WHERE NOT c.ok) AS failures
        FROM check_results c
        WHERE c.monitor_id = :monitor_id
          AND c.checked_at >= unrolled.hour AT TIME ZONE 'UTC'
          AND c.checked_at <  (unrolled.hour + interval '1 hour') AT TIME ZONE 'UTC'
    ) raw
),
daily AS (
    SELECT hour::date AS day, sum(checks) AS checks, sum(failures) AS failures
    FROM hourly
    GROUP BY 1
)
SELECT
    days.day,
    COALESCE(daily.checks, 0)::bigint   AS checks,
    COALESCE(daily.failures, 0)::bigint AS failures
FROM days
LEFT JOIN daily USING (day)
ORDER BY days.day
""")


async def daily_uptime(
    db: AsyncSession, monitor_id: UUID, *, days: int = DEFAULT_UPTIME_DAYS
) -> list[DailyUptime]:
    # The planner cannot tell how few hours lack a rollup, so it overestimates the
    # cost enough to trigger JIT. Compiling took ~190 ms for a ~3 ms query.
    await db.execute(text("SET LOCAL jit = off"))
    rows = (await db.execute(_DAILY_UPTIME_SQL, {"monitor_id": monitor_id, "days": days})).all()
    return [DailyUptime(day=row.day, checks=row.checks, failures=row.failures) for row in rows]


_WINDOW_UPTIME_SQL = text("""
SELECT
    count(*)                       AS checks,
    count(*) FILTER (WHERE NOT ok) AS failures,
    -- percentile_cont needs a sorted set; NULL latencies (timeouts) are
    -- excluded so they don't skew the percentile toward zero.
    COALESCE(
        percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
            FILTER (WHERE latency_ms IS NOT NULL),
        0
    ) AS p95_ms
FROM check_results
WHERE monitor_id = :monitor_id
  AND checked_at >= :since
""")


@dataclass(frozen=True)
class WindowUptime:
    checks: int
    failures: int
    p95_ms: int

    @property
    def uptime_pct(self) -> float:
        if self.checks == 0:
            return 0.0
        return round(100.0 * (self.checks - self.failures) / self.checks, 3)


async def window_uptime(db: AsyncSession, monitor_id: UUID, *, since: datetime) -> WindowUptime:
    row = (await db.execute(_WINDOW_UPTIME_SQL, {"monitor_id": monitor_id, "since": since})).one()
    return WindowUptime(checks=row.checks, failures=row.failures, p95_ms=int(row.p95_ms or 0))


WINDOWS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
}
