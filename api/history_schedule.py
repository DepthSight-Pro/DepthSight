"""Check for missing historical partitions once per UTC day."""

import asyncio
import logging
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select

from api import models
from api.cloud_compute import CLOSED, hold_compute_lock, utc_now
from api.database import AsyncSessionLocal

logger = logging.getLogger(__name__)
DAILY_SCAN = "history_daily_scan"
FAILED_RETRY_DELAY = timedelta(minutes=30)


async def daily_attempt(db, marker, now):
    previous = marker.value if marker else {}
    if previous.get("date") != now.date().isoformat():
        return 1
    if previous.get("attempt", 1) >= 2 or not previous.get("task_id"):
        return None
    job = await db.get(models.CloudComputeJob, previous["task_id"])
    if not job or job.state != CLOSED:
        return None
    task = await db.scalar(
        select(models.Task).where(models.Task.task_id == previous["task_id"])
    )
    if not task or not (
        task.status in {"FAILED", "FAILURE", "REVOKED"}
        or (task.results or {}).get("publication") == "failed"
    ):
        return None
    closed = max(
        (stamp for stamp in (job.stopped_at, task.completed_at) if stamp),
        default=job.created_at,
    )
    if closed.tzinfo is None:
        closed = closed.replace(tzinfo=now.tzinfo)
    return 2 if now - closed >= FAILED_RETRY_DELAY else None


async def admit_daily_scan(admin_id):
    from api.routes.admin import CatchUpRequest, catch_up_history

    now = utc_now()
    today = now.date().isoformat()
    async with AsyncSessionLocal() as db:
        await hold_compute_lock(db)
        marker = await db.get(models.SystemSetting, DAILY_SCAN)
        attempt = await daily_attempt(db, marker, now)
        if attempt is None:
            return
        admin = await db.get(models.User, admin_id)
        if not admin or not admin.is_active or admin.role != "admin":
            raise ValueError("A current admin is required for daily history updates")
        try:
            result = await catch_up_history(
                CatchUpRequest(), None, db, admin, commit=False, daily=True
            )
        except HTTPException as exc:
            if exc.status_code in {409, 429}:
                return
            raise
        await db.merge(
            models.SystemSetting(
                key=DAILY_SCAN,
                value={
                    "date": today,
                    "task_id": result.get("task_id"),
                    "attempt": attempt,
                },
            )
        )
        await db.commit()


async def run_daily_history_scan(admin_id):
    while True:
        try:
            if utc_now().hour >= 6:
                await admit_daily_scan(admin_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Daily history scan will retry (%s)", type(exc).__name__)
        await asyncio.sleep(60)
