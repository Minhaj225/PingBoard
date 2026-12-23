"""Retention drops whole days, and never a day that was not summarised first."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.monitors import partitions
from app.monitors.partitions import create_partitions, list_partitions
from app.monitors.rollups import backfill_missing_rollups, drop_expired_partitions, rollup_hour
from app.workers import main as worker_main
from app.workers import maintenance
from tests.factories import add_check, add_rollup, make_monitor, open_hour, utc_midnight

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def db(scratch_sessions: Sessions) -> AsyncIterator[AsyncSession]:
    today = utc_midnight().date()
    async with scratch_sessions() as session:
        await create_partitions(
            session, start=today - timedelta(days=33), end=today + timedelta(days=1)
        )
        await session.commit()
        yield session


async def rollups(db: AsyncSession, monitor: UUID) -> dict[datetime, tuple[int, int, int]]:
    rows = await db.execute(
        text("SELECT hour, checks, failures, p95_ms FROM rollups_hourly WHERE monitor_id = :m"),
        {"m": monitor},
    )
    return {r.hour.astimezone(UTC): (r.checks, r.failures, r.p95_ms) for r in rows}


async def ages(db: AsyncSession) -> set[int]:
    today = utc_midnight().date()
    return {(today - day).days for day in await list_partitions(db)}


def day(age: int) -> date:
    return utc_midnight(age).date()


async def test_drops_days_wholly_past_retention_and_keeps_the_boundary_day(
    db: AsyncSession,
) -> None:
    dropped = await drop_expired_partitions(db, older_than_days=30)

    # Day 30 ends 29-30 days ago, so part of it is still inside the window.
    assert dropped == [day(33), day(32), day(31)]
    assert max(await ages(db)) == 30


async def test_missing_rollups_are_backfilled_before_the_drop(db: AsyncSession) -> None:
    monitor = await make_monitor(db)
    hour = utc_midnight(32) + timedelta(hours=4)
    await add_check(db, monitor, hour, latency_ms=10)
    await add_check(db, monitor, hour + timedelta(minutes=59), ok=False, latency_ms=10)
    await db.commit()

    assert day(32) in await drop_expired_partitions(db, older_than_days=30)
    assert await rollups(db, monitor) == {hour: (2, 1, 10)}


async def test_existing_rollup_of_a_partly_pruned_hour_is_not_overwritten(
    db: AsyncSession,
) -> None:
    monitor = await make_monitor(db)
    hour = utc_midnight(32)
    await add_rollup(db, monitor, hour, checks=60, failures=5, p95_ms=70)
    await add_check(db, monitor, hour + timedelta(minutes=50))
    await db.commit()

    assert day(32) in await drop_expired_partitions(db, older_than_days=30)
    assert await rollups(db, monitor) == {hour: (60, 5, 70)}


async def test_partition_still_missing_a_rollup_is_kept_and_logged(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    monitor = await make_monitor(db)
    await add_check(db, monitor, utc_midnight(32))
    # A database that silently refuses the rollup, so the backfill cannot help.
    await db.execute(
        text(
            "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'"
        )
    )
    await db.execute(
        text(
            "CREATE TRIGGER refuse BEFORE INSERT ON rollups_hourly"
            " FOR EACH ROW EXECUTE FUNCTION refuse()"
        )
    )
    await db.commit()

    with caplog.at_level(logging.ERROR):
        dropped = await drop_expired_partitions(db, older_than_days=30)

    assert dropped == [day(33), day(31)]
    assert 32 in await ages(db)
    assert any(r.__dict__.get("missing_rollups") == 1 for r in caplog.records)


async def test_locked_table_is_retried_then_skipped(
    db: AsyncSession,
    scratch_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(partitions, "LOCK_TIMEOUT_MS", 50)
    monkeypatch.setattr(partitions, "LOCK_RETRY_DELAY_S", 0.01)
    async with scratch_sessions() as reader:
        await reader.execute(text("SELECT count(*) FROM check_results"))
        with caplog.at_level(logging.WARNING):
            assert await drop_expired_partitions(db, older_than_days=30) == []

    retries = [r for r in caplog.records if "retrying" in r.message]
    skipped = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(retries) == 3 * (partitions.LOCK_ATTEMPTS - 1)
    assert len(skipped) == 3
    assert await drop_expired_partitions(db, older_than_days=30) == [day(33), day(32), day(31)]


async def test_backfill_leaves_the_open_hour_alone(db: AsyncSession) -> None:
    monitor = await make_monitor(db)
    await add_check(db, monitor, open_hour())
    await add_check(db, monitor, open_hour() - timedelta(hours=2))

    written = await backfill_missing_rollups(
        db, start=utc_midnight(1), end=utc_midnight() + timedelta(days=1)
    )

    assert written == 1
    assert set(await rollups(db, monitor)) == {open_hour() - timedelta(hours=2)}


async def test_backfill_matches_the_hourly_job(db: AsyncSession) -> None:
    monitor = await make_monitor(db)
    hour = utc_midnight(2)
    for n in range(20):
        await add_check(db, monitor, hour + timedelta(minutes=n), ok=n % 4 != 0, latency_ms=n * 10)
    await rollup_hour(db, hour_start=hour)
    expected = await rollups(db, monitor)
    await db.execute(text("DELETE FROM rollups_hourly"))

    await backfill_missing_rollups(db, start=hour, end=hour + timedelta(days=1))

    assert expected == await rollups(db, monitor) != {}


class TestWorkerJobs:
    @pytest.fixture(autouse=True)
    def _scratch(self, monkeypatch: pytest.MonkeyPatch, scratch_sessions: Sessions) -> None:
        monkeypatch.setattr(maintenance, "SessionLocal", scratch_sessions)

    async def test_daily_job_repairs_missed_hours_inside_retention(self, db: AsyncSession) -> None:
        monitor = await make_monitor(db)
        hour = utc_midnight(10) + timedelta(hours=7)
        await add_check(db, monitor, hour)
        await db.commit()

        result = await maintenance.prune_old_checks({})

        assert result == {"backfilled": 1, "dropped": 3}
        assert list(await rollups(db, monitor)) == [hour]

    async def test_startup_creates_the_runway(
        self, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx: dict[str, Any] = {}
        # Would replace pytest's own log handlers.
        monkeypatch.setattr(worker_main, "configure_logging", lambda *a, **k: None)
        await worker_main.startup(ctx)
        await ctx["http_client"].aclose()

        assert min(await ages(db)) == -7

    async def test_startup_survives_a_database_error(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def broken(*args: object, **kwargs: object) -> None:
            raise OSError("database is away")

        monkeypatch.setattr(maintenance, "ensure_partitions", broken)
        monkeypatch.setattr(worker_main, "configure_logging", lambda *a, **k: None)
        ctx: dict[str, Any] = {}
        with caplog.at_level(logging.ERROR):
            await worker_main.startup(ctx)
        await ctx["http_client"].aclose()

        assert "partition" in caplog.text

    def test_partition_job_is_scheduled_daily(self) -> None:
        names = {job.coroutine.__name__: job for job in worker_main.WorkerSettings.cron_jobs}
        job = names["create_check_partitions"]
        assert isinstance(job.hour, set) and len(job.hour) == 1


@pytest.mark.parametrize("days", [0, -1])
def test_retention_below_one_day_is_refused(days: int) -> None:
    """It would make today's partition, or a future one, eligible for dropping."""
    with pytest.raises(ValidationError):
        Settings(RAW_RETENTION_DAYS=days)
