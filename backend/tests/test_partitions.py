"""Daily partitions of check_results, on real PostgreSQL."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.monitors import partitions
from app.monitors.models import CheckResult, Monitor
from app.monitors.partitions import (
    create_partitions,
    ensure_partitions,
    list_partitions,
    parse_partition_name,
    partition_name,
)
from app.monitors.service import list_checks
from tests.factories import add_check, make_monitor, partition_of, utc_midnight

Sessions = async_sessionmaker[AsyncSession]
TODAY = date(2026, 3, 10)


@pytest.fixture
def fast_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(partitions, "LOCK_TIMEOUT_MS", 50)
    monkeypatch.setattr(partitions, "LOCK_RETRY_DELAY_S", 0.01)


class TestNames:
    def test_round_trip(self) -> None:
        assert partition_name(TODAY) == "check_results_p20260310"
        assert parse_partition_name("check_results_p20260310") == TODAY

    @pytest.mark.parametrize(
        "name",
        [
            "check_results_p20260231",
            "check_results_p2026031",
            "check_results_p20260310_old",
            "check_results_p20260310\n",
            "check_results_p\u0662\u0660\u0662\u0666\u0660\u0663\u0661\u0660",
            'check_results_p20260310"; DROP TABLE monitors; --',
            "monitors",
        ],
    )
    def test_anything_else_is_rejected(self, name: str) -> None:
        assert parse_partition_name(name) is None


@pytest.mark.parametrize("zone", ["UTC", "Asia/Kolkata", "America/Los_Angeles"])
async def test_rows_route_by_utc_day(scratch_sessions: Sessions, zone: str) -> None:
    midnight = datetime(2026, 3, 11, tzinfo=UTC)
    async with scratch_sessions() as db:
        await db.execute(text("SELECT set_config('timezone', :zone, false)"), {"zone": zone})
        await create_partitions(db, start=TODAY, end=TODAY + timedelta(days=1))
        monitor = await make_monitor(db)
        before = await add_check(db, monitor, midnight - timedelta(microseconds=1))
        after = await add_check(db, monitor, midnight)

        assert await partition_of(db, before) == "check_results_p20260310"
        assert await partition_of(db, after) == "check_results_p20260311"


async def test_new_partition_has_the_index_and_cascading_fk(scratch_sessions: Sessions) -> None:
    async with scratch_sessions() as db:
        await create_partitions(db, start=TODAY, end=TODAY)
        child = "'check_results_p20260310'::regclass"
        indexes = (
            await db.scalars(
                text(f"SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid = {child}")
            )
        ).all()
        fk = await db.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                f" WHERE conrelid = {child} AND contype = 'f'"
            )
        )

    assert any("(monitor_id, checked_at DESC)" in definition for definition in indexes)
    assert any("UNIQUE" in d and "(id, checked_at)" in d for d in indexes)
    assert fk == "FOREIGN KEY (monitor_id) REFERENCES monitors(id) ON DELETE CASCADE"


class TestEnsure:
    async def test_creates_today_and_seven_days_ahead(self, scratch_sessions: Sessions) -> None:
        async with scratch_sessions() as db:
            created = await ensure_partitions(db, today=TODAY)
            assert created == [TODAY + timedelta(days=n) for n in range(8)]
            assert sorted(await list_partitions(db)) == created

    async def test_second_run_creates_nothing(self, scratch_sessions: Sessions) -> None:
        async with scratch_sessions() as db:
            await ensure_partitions(db, today=TODAY)
            assert await ensure_partitions(db, today=TODAY) == []

    async def test_concurrent_workers_create_each_partition_once(
        self, scratch_sessions: Sessions
    ) -> None:
        async def worker() -> list[date]:
            async with scratch_sessions() as db:
                return await ensure_partitions(db, today=TODAY)

        results = await asyncio.gather(*(worker() for _ in range(5)))

        created = sorted(day for result in results for day in result)
        assert created == [TODAY + timedelta(days=n) for n in range(8)]

    async def test_does_not_block_check_inserts(self, scratch_sessions: Sessions) -> None:
        async with scratch_sessions() as writer, scratch_sessions() as db:
            await create_partitions(db, start=TODAY, end=TODAY)
            await db.commit()
            monitor = await make_monitor(writer)
            await writer.commit()
            await add_check(writer, monitor, datetime(2026, 3, 10, 12, tzinfo=UTC))

            # The writer's transaction is still open here.
            assert len(await ensure_partitions(db, today=TODAY)) == 7

    async def test_short_runway_is_logged_as_an_error(
        self, scratch_sessions: Sessions, fast_locks: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with scratch_sessions() as blocker, scratch_sessions() as db:
            await create_partitions(db, start=TODAY, end=TODAY + timedelta(days=2))
            await db.commit()
            await blocker.execute(text("LOCK TABLE check_results IN ACCESS EXCLUSIVE MODE"))
            release = asyncio.get_running_loop().call_later(
                0.6, lambda: asyncio.ensure_future(blocker.rollback())
            )
            with caplog.at_level(logging.ERROR):
                created = await ensure_partitions(db, today=TODAY)
            release.cancel()

        assert created == []
        assert any("runway" in r.message and r.__dict__.get("missing_days") for r in caplog.records)


async def test_partition_with_unexpected_bounds_is_not_trusted(
    scratch_sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    async with scratch_sessions() as db:
        await db.execute(
            text(
                "CREATE TABLE check_results_p20260101 PARTITION OF check_results"
                " FOR VALUES FROM ('2026-01-01 00:00+00') TO ('2026-06-01 00:00+00')"
            )
        )
        with caplog.at_level(logging.ERROR):
            assert await list_partitions(db) == set()
    assert "unexpected partition" in caplog.text


async def test_deleting_a_monitor_cascades_across_partitions(db_session: AsyncSession) -> None:
    doomed, kept = await make_monitor(db_session), await make_monitor(db_session)
    for age in (0, 1, 20):
        await add_check(db_session, doomed, utc_midnight(age))
        await add_check(db_session, kept, utc_midnight(age))

    await db_session.execute(text("DELETE FROM monitors WHERE id = :id"), {"id": doomed})

    async def count(monitor: object) -> int | None:
        return await db_session.scalar(
            select(func.count()).select_from(CheckResult).where(CheckResult.monitor_id == monitor)
        )

    assert (await count(doomed), await count(kept)) == (0, 3)
    assert await db_session.scalar(select(Monitor.id).where(Monitor.id == kept)) == kept


async def test_checks_page_newest_first_across_partitions(db_session: AsyncSession) -> None:
    monitor = await make_monitor(db_session)
    start = utc_midnight(3) - timedelta(hours=2)
    times = [start + timedelta(minutes=40 * n) for n in range(100)]
    for at in times:
        await add_check(db_session, monitor, at)

    seen: list[datetime] = []
    cursor = None
    while page := await list_checks(db_session, monitor_id=monitor, limit=7, cursor=cursor):
        seen += [row.checked_at for row in page]
        cursor = page[-1].checked_at

    assert seen == sorted(times, reverse=True)
