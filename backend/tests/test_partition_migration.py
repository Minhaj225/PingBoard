"""The partitioning migration, run by the real Alembic CLI on a populated database."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

BACKEND = Path(__file__).resolve().parent.parent
BEFORE = "409a3399698d"

MONITOR = "00000000-0000-0000-0000-00000000000a"
INSERT = text("""
    INSERT INTO check_results (id, monitor_id, checked_at, ok, status_code, latency_ms, error)
    VALUES (gen_random_uuid(), CAST(:m AS uuid), now(), true, 200, 5, NULL)
""")


async def alembic(url: str, *args: str) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        *args,
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": url},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    return process.returncode or 0, output.decode()


async def migrate(url: str, *args: str) -> None:
    code, output = await alembic(url, *args)
    assert code == 0, output


async def contents(engine: AsyncEngine) -> list[Any]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT id, monitor_id, checked_at, ok, status_code, latency_ms, error"
                " FROM check_results ORDER BY id"
            )
        )
        return [tuple(row) for row in rows]


async def scalar(engine: AsyncEngine, sql: str) -> Any:
    async with engine.connect() as conn:
        return await conn.scalar(text(sql))


@pytest.fixture
async def populated(scratch_url: str) -> AsyncIterator[AsyncEngine]:
    """The old schema holding 40 days of checks, including NULLs and exact midnights."""
    await migrate(scratch_url, "upgrade", BEFORE)
    engine = create_async_engine(scratch_url)
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organizations (id, name, slug) VALUES (gen_random_uuid(), 'A', 'a')")
        )
        await conn.execute(
            text(
                "INSERT INTO monitors (id, org_id, name, url)"
                " SELECT CAST(:m AS uuid), id, 'API', 'https://example.com' FROM organizations"
            ),
            {"m": MONITOR},
        )
        await conn.execute(
            text("""
                INSERT INTO check_results
                    (id, monitor_id, checked_at, ok, status_code, latency_ms, error)
                SELECT gen_random_uuid(), CAST(:m AS uuid), at, n % 7 <> 0,
                       CASE WHEN n % 7 <> 0 THEN 200 END,
                       CASE WHEN n % 5 <> 0 THEN n END,
                       CASE WHEN n % 7 = 0 THEN 'timeout é ' || n END
                FROM generate_series(0, 1920) AS n,
                     LATERAL (SELECT (date_trunc('day', now() AT TIME ZONE 'UTC')
                                      AT TIME ZONE 'UTC') - n * interval '30 minutes' AS at) t
            """),
            {"m": MONITOR},
        )
    yield engine
    await engine.dispose()


async def test_upgrade_and_downgrade_preserve_every_row(
    populated: AsyncEngine, scratch_url: str
) -> None:
    before = await contents(populated)
    assert len(before) == 1921

    await migrate(scratch_url, "upgrade", "head")
    assert await contents(populated) == before
    assert (
        await scalar(
            populated, "SELECT relkind::text FROM pg_class WHERE relname = 'check_results'"
        )
        == "p"
    )
    # 40 days back, today, and 7 days ahead.
    children = "SELECT count(*) FROM pg_inherits WHERE inhparent = 'check_results'::regclass"
    assert await scalar(populated, children) == 48
    await migrate(scratch_url, "check")

    await migrate(scratch_url, "downgrade", BEFORE)
    assert await contents(populated) == before
    assert (
        await scalar(
            populated,
            "SELECT string_agg(pg_get_constraintdef(oid), '; ' ORDER BY contype)"
            " FROM pg_constraint WHERE conrelid = 'check_results'::regclass"
            " AND contype IN ('f', 'p')",
        )
        == "FOREIGN KEY (monitor_id) REFERENCES monitors(id) ON DELETE CASCADE; PRIMARY KEY (id)"
    )
    leftovers = "SELECT count(*) FROM pg_class WHERE relname LIKE 'check_results_p2%'"
    assert await scalar(populated, leftovers) == 0

    await migrate(scratch_url, "upgrade", "head")
    assert await contents(populated) == before


async def test_migrated_schema_matches_the_model_schema(
    populated: AsyncEngine, scratch_url: str, test_engine: AsyncEngine
) -> None:
    """`alembic check` compares neither primary keys nor partitioning."""
    await migrate(scratch_url, "upgrade", "head")
    shape = """
        SELECT pg_get_partkeydef('check_results'::regclass) || ' | ' || (
            SELECT string_agg(conname || ' ' || pg_get_constraintdef(oid), ', ' ORDER BY conname)
            FROM pg_constraint WHERE conrelid = 'check_results'::regclass AND contype IN ('f', 'p')
        ) || ' | ' || (
            SELECT string_agg(pg_get_indexdef(indexrelid), ', ' ORDER BY indexrelid::regclass::text)
            FROM pg_index WHERE indrelid = 'check_results'::regclass
        )
    """
    migrated = await scalar(populated, shape)
    assert migrated == await scalar(test_engine, shape)
    assert "PRIMARY KEY (id, checked_at)" in migrated


async def test_autogenerate_still_reports_a_genuinely_unknown_table(scratch_url: str) -> None:
    await migrate(scratch_url, "upgrade", "head")
    engine = create_async_engine(scratch_url)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE check_results_p20990101 (id int)"))
    await engine.dispose()

    code, output = await alembic(scratch_url, "check")
    assert code != 0
    assert "check_results_p20990101" in output


async def test_empty_table_gets_today_and_the_runway(scratch_url: str) -> None:
    await migrate(scratch_url, "upgrade", "head")
    engine = create_async_engine(scratch_url)
    children = "SELECT count(*) FROM pg_inherits WHERE inhparent = 'check_results'::regclass"
    assert await scalar(engine, children) == 8
    await engine.dispose()


async def test_write_blocked_by_the_migration_lands_in_the_new_table(
    populated: AsyncEngine, scratch_url: str
) -> None:
    """The old worker may still be running, and its insert must not be lost."""
    before = len(await contents(populated))
    async with populated.connect() as holder:
        # Holding a read lock lets the copy run but stalls the final swap.
        await holder.execute(text("SELECT 1 FROM check_results LIMIT 1"))
        migration = asyncio.create_task(alembic(scratch_url, "upgrade", "head"))
        waiting = "SELECT count(*) FROM pg_locks WHERE NOT granted AND mode = 'AccessExclusiveLock'"
        for _ in range(200):
            if await scalar(populated, waiting):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the migration never reached the swap")

        async def old_worker_insert() -> None:
            async with populated.begin() as conn:
                await conn.execute(INSERT, {"m": MONITOR})

        insert = asyncio.create_task(old_worker_insert())
        await asyncio.sleep(0.3)
        assert not insert.done()
        await holder.rollback()
        code, output = await migration
        assert code == 0, output
        await insert

    assert len(await contents(populated)) == before + 1


async def test_downgrade_with_duplicate_ids_fails_without_losing_rows(
    populated: AsyncEngine, scratch_url: str
) -> None:
    await migrate(scratch_url, "upgrade", "head")
    async with populated.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO check_results (id, monitor_id, checked_at, ok)"
                " SELECT id, monitor_id, checked_at + interval '1 second', ok"
                " FROM check_results LIMIT 1"
            )
        )
    before = await contents(populated)

    code, output = await alembic(scratch_url, "downgrade", BEFORE)

    assert code != 0
    assert "is duplicated" in output
    assert await contents(populated) == before


async def test_foreign_key_is_enforced_after_upgrade(
    populated: AsyncEngine, scratch_url: str
) -> None:
    await migrate(scratch_url, "upgrade", "head")
    with pytest.raises(IntegrityError):
        async with populated.begin() as conn:
            await conn.execute(INSERT, {"m": "00000000-0000-0000-0000-00000000dead"})
