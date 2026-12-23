"""The 90-day bar: rollups for summarised hours, raw rows for everything else."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.status_pages.queries import DailyUptime, daily_uptime
from tests.factories import add_check, add_rollup, make_monitor, open_hour, utc_midnight


def by_age(days: list[DailyUptime]) -> dict[int, tuple[int, int]]:
    today = utc_midnight().date()
    return {(today - d.day).days: (d.checks, d.failures) for d in days}


async def test_days_older_than_raw_retention_come_from_rollups(db_session: AsyncSession) -> None:
    monitor = await make_monitor(db_session)
    await add_rollup(db_session, monitor, utc_midnight(60), checks=100, failures=7)
    await add_rollup(
        db_session, monitor, utc_midnight(60) + timedelta(hours=23), checks=20, failures=1
    )

    assert by_age(await daily_uptime(db_session, monitor))[60] == (120, 8)


async def test_rolled_up_hour_with_raw_rows_is_counted_once(db_session: AsyncSession) -> None:
    """The rollup wins: raw rows for that hour may already be partly pruned."""
    monitor = await make_monitor(db_session)
    hour = utc_midnight(2) + timedelta(hours=5)
    await add_rollup(db_session, monitor, hour, checks=60, failures=3)
    for minute in range(4):
        await add_check(db_session, monitor, hour + timedelta(minutes=minute))

    assert by_age(await daily_uptime(db_session, monitor))[2] == (60, 3)


async def test_missed_hour_is_read_from_raw_beside_rolled_up_hours(
    db_session: AsyncSession,
) -> None:
    monitor = await make_monitor(db_session)
    day = utc_midnight(3)
    await add_rollup(db_session, monitor, day + timedelta(hours=1), checks=60, failures=2)
    await add_check(db_session, monitor, day + timedelta(hours=2), ok=False)
    await add_check(db_session, monitor, day + timedelta(hours=2, minutes=59, seconds=59))

    assert by_age(await daily_uptime(db_session, monitor))[3] == (62, 3)


async def test_open_hour_is_read_from_raw(db_session: AsyncSession) -> None:
    monitor = await make_monitor(db_session)
    hour = open_hour()
    await add_check(db_session, monitor, hour, ok=False)

    age = (utc_midnight().date() - hour.date()).days
    assert by_age(await daily_uptime(db_session, monitor))[age] == (1, 1)


async def test_every_day_is_present_and_gaps_are_explicit(db_session: AsyncSession) -> None:
    monitor = await make_monitor(db_session)
    await add_rollup(db_session, monitor, utc_midnight(89), checks=10)
    await add_rollup(db_session, monitor, utc_midnight(90), checks=99)

    days = await daily_uptime(db_session, monitor)

    assert [d.day for d in days] == [utc_midnight(age).date() for age in range(89, -1, -1)]
    assert days[0].checks == 10
    assert {d.state for d in days[1:]} == {"no_data"}


async def test_another_monitors_history_is_not_included(db_session: AsyncSession) -> None:
    mine, other = await make_monitor(db_session), await make_monitor(db_session)
    await add_rollup(db_session, other, utc_midnight(40), checks=10)
    await add_check(db_session, other, utc_midnight(4))

    assert all(d.checks == 0 for d in await daily_uptime(db_session, mine))


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "America/New_York", "Asia/Kolkata"])
async def test_days_are_utc_whatever_the_session_timezone(
    db_session: AsyncSession, zone: str
) -> None:
    monitor = await make_monitor(db_session)
    await add_check(db_session, monitor, utc_midnight(5) - timedelta(microseconds=1))
    await add_check(db_session, monitor, utc_midnight(5))
    await add_rollup(db_session, monitor, utc_midnight(50), checks=3)
    await db_session.execute(text("SELECT set_config('timezone', :zone, true)"), {"zone": zone})

    ages = by_age(await daily_uptime(db_session, monitor))

    assert (ages[6], ages[5], ages[50]) == ((1, 0), (1, 0), (3, 0))
