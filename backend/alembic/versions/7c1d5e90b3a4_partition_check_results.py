"""partition check_results by day

Revision ID: 7c1d5e90b3a4
Revises: 409a3399698d
Create Date: 2026-12-23 12:00:00.000000

Copies every row into a table partitioned by UTC day, then swaps it in. All of it
is one transaction, so a failure at any point leaves the original untouched.

Writes to check_results wait for the whole copy. Reads continue until the swap at
the end. The copy needs free disk space for a second table and its indexes.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

from alembic import op
import sqlalchemy as sa


revision: str = "7c1d5e90b3a4"
down_revision: str | None = "409a3399698d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DAYS_AHEAD = 7

COLUMNS = "id, monitor_id, checked_at, ok, status_code, latency_ms, error"


def upgrade() -> None:
    _block_writes()
    _create_copy_target("PARTITION BY RANGE (checked_at)")

    first, last = _day_range()
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        op.execute(
            f"CREATE TABLE check_results_p{day:%Y%m%d} PARTITION OF check_results_new"
            f" FOR VALUES FROM ('{day} 00:00:00+00')"
            f" TO ('{day + timedelta(days=1)} 00:00:00+00')"
        )

    _copy_and_swap(primary_key="id, checked_at")


def downgrade() -> None:
    """Back to one plain table, keeping every row that still exists.

    Fails, changing nothing, if two rows share an `id`: the partitioned table
    allows that and the old primary key does not.
    """
    _block_writes()
    _create_copy_target("")
    _copy_and_swap(primary_key="id")


def _block_writes() -> None:
    # Give up rather than queue indefinitely behind a long-running statement.
    op.execute("SET LOCAL lock_timeout = '30s'")
    # Conflicts with INSERT/UPDATE/DELETE but not SELECT. An old worker that is
    # still running waits here, and its rows go to the new table afterwards.
    op.execute("LOCK TABLE check_results IN SHARE ROW EXCLUSIVE MODE")


def _create_copy_target(partitioning: str) -> None:
    op.execute(f"""
        CREATE TABLE check_results_new (
            monitor_id uuid NOT NULL,
            checked_at timestamp with time zone DEFAULT now() NOT NULL,
            ok boolean NOT NULL,
            status_code integer,
            latency_ms integer,
            error text,
            id uuid NOT NULL
        ) {partitioning}
    """)


def _day_range() -> tuple[date, date]:
    """From the oldest row to the end of the runway, or the newest row if later."""
    today, oldest, newest = (
        op.get_bind()
        .execute(
            sa.text("""
                SELECT (now() AT TIME ZONE 'UTC')::date,
                       (min(checked_at) AT TIME ZONE 'UTC')::date,
                       (max(checked_at) AT TIME ZONE 'UTC')::date
                FROM check_results
            """)
        )
        .one()
    )
    runway_end = today + timedelta(days=DAYS_AHEAD)
    return min(oldest or today, today), max(newest or today, runway_end)


def _copy_and_swap(*, primary_key: str) -> None:
    op.execute(
        f"INSERT INTO check_results_new ({COLUMNS}) SELECT {COLUMNS} FROM check_results"  # noqa: S608
    )

    # Built after the copy, which is much faster than maintaining them during it.
    op.execute(
        "ALTER TABLE check_results_new"
        f" ADD CONSTRAINT check_results_new_pkey PRIMARY KEY ({primary_key})"
    )
    op.execute(
        "CREATE INDEX ix_check_results_new_monitor_checked"
        " ON check_results_new (monitor_id, checked_at DESC)"
    )
    # Last, because it blocks updates to `monitors` until the commit.
    op.execute(
        "ALTER TABLE check_results_new ADD CONSTRAINT check_results_monitor_id_fkey"
        " FOREIGN KEY (monitor_id) REFERENCES monitors (id) ON DELETE CASCADE"
    )

    old_count, new_count = (
        op.get_bind()
        .execute(
            sa.text("""
                SELECT (SELECT count(*) FROM check_results),
                       (SELECT count(*) FROM check_results_new)
            """)
        )
        .one()
    )
    if old_count != new_count:
        raise RuntimeError(
            f"check_results copy is incomplete: {old_count} rows before, {new_count} after"
        )

    # Before the swap, so that reads are not blocked while it runs.
    op.execute("ANALYZE check_results_new")

    # From here reads wait too, until the commit. Dropping a partitioned table
    # drops its partitions with it.
    op.execute("DROP TABLE check_results")
    op.execute("ALTER TABLE check_results_new RENAME TO check_results")
    op.execute("ALTER INDEX check_results_new_pkey RENAME TO check_results_pkey")
    op.execute(
        "ALTER INDEX ix_check_results_new_monitor_checked RENAME TO ix_check_results_monitor_checked"
    )
