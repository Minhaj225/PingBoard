"""Scheduled maintenance jobs: hourly rollups, partitions and raw-data retention."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.monitors.partitions import day_start, ensure_partitions, list_partitions
from app.monitors.rollups import (
    backfill_missing_rollups,
    drop_expired_partitions,
    previous_hour,
    rollup_hour,
)

logger = logging.getLogger(__name__)


async def rollup_previous_hour(ctx: dict[str, Any]) -> dict[str, int]:
    """Aggregate the most recent *closed* hour into `rollups_hourly`.

    Only a closed hour is rolled up: summarising the current one would write a
    partial row. The upsert makes a re-run harmless, so a retry after a crash
    simply recomputes.
    """
    hour = previous_hour(datetime.now(UTC))

    async with SessionLocal() as db:
        rows = await rollup_hour(db, hour_start=hour)

    logger.info("hourly rollup complete", extra={"hour": hour.isoformat(), "rows": rows})
    return {"hour_rows": rows}


async def create_check_partitions(ctx: dict[str, Any]) -> dict[str, int]:
    """Keep a week of `check_results` partitions ready ahead of time."""
    async with SessionLocal() as db:
        created = await ensure_partitions(db)

    return {"created": len(created)}


async def prune_old_checks(ctx: dict[str, Any]) -> dict[str, int]:
    """Repair missed rollups, then drop days of raw checks past retention.

    Retention is a deliberate trade: beyond the window, history stays available
    at hourly resolution via rollups, but individual probe results are gone.
    Keep `RAW_RETENTION_DAYS` high (or disable this job) if per-check forensics
    matter more than table size.
    """
    settings = get_settings()
    backfilled = 0

    async with SessionLocal() as db:
        days = await list_partitions(db)
        await db.commit()
        # A day at a time, so each statement reads one partition and commits.
        for day in sorted(days):
            start = day_start(day)
            if start > datetime.now(UTC):
                break
            backfilled += await backfill_missing_rollups(
                db, start=start, end=start + timedelta(days=1)
            )
        if backfilled:
            logger.warning("backfilled missed hourly rollups", extra={"rows": backfilled})

        dropped = await drop_expired_partitions(db, older_than_days=settings.RAW_RETENTION_DAYS)

    return {"backfilled": backfilled, "dropped": len(dropped)}
