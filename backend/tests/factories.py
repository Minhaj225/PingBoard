"""Row builders shared by the partitioning, retention and uptime tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.models_registry import CheckResult, Monitor, Organization, RollupHourly


def utc_midnight(days_ago: int = 0) -> datetime:
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=days_ago)


def open_hour() -> datetime:
    return datetime.now(UTC).replace(minute=0, second=0, microsecond=0)


async def make_monitor(db: AsyncSession) -> UUID:
    org = Organization(name="Acme", slug=f"acme-{uuid4().hex}")
    db.add(org)
    await db.flush()
    monitor = Monitor(org_id=org.id, name="API", url="https://example.com")
    db.add(monitor)
    await db.flush()
    return monitor.id


async def add_check(
    db: AsyncSession, monitor_id: UUID, at: datetime, *, ok: bool = True, latency_ms: int = 100
) -> UUID:
    check = CheckResult(monitor_id=monitor_id, checked_at=at, ok=ok, latency_ms=latency_ms)
    db.add(check)
    await db.flush()
    return check.id


async def add_rollup(
    db: AsyncSession,
    monitor_id: UUID,
    hour: datetime,
    *,
    checks: int,
    failures: int = 0,
    p95_ms: int = 50,
) -> None:
    db.add(
        RollupHourly(
            monitor_id=monitor_id, hour=hour, checks=checks, failures=failures, p95_ms=p95_ms
        )
    )
    await db.flush()


async def partition_of(db: AsyncSession, check_id: UUID) -> str:
    """Name of the child table that physically holds a check."""
    name = await db.scalar(
        text("SELECT tableoid::regclass::text FROM check_results WHERE id = :id"),
        {"id": check_id},
    )
    assert isinstance(name, str)
    return name
