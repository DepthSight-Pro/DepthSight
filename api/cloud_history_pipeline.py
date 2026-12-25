"""Admission for operator and Simulation Lab history candidates."""

from datetime import timedelta
import os

from sqlalchemy import select

from api.cloud_compute import (
    CLOSED,
    ComputeUnavailable,
    hold_compute_lock,
    reserve_job,
    utc_now,
)
from api.models import CloudComputeJob, Task
from infra.history_incremental import ALLOW_ARCHIVE_GAPS, ARCHIVE_GAPS
from infra.history_pipeline import TASK_NAME
from infra.pipeline_execution import OPTIONS, settings


async def queue_history_candidate(db, user_id, params, *, operator):
    resource_class = "medium"
    if operator:
        try:
            profile, options = settings(utc_now())
            if (
                options["capacity"] == "SPOT_PREFERRED"
                and os.getenv("HUB_COMPUTE_PROVIDER", "aws") != "aws"
            ):
                raise ValueError(
                    "Spot fallback is currently available through the direct AWS provider"
                )
        except ValueError as exc:
            raise ComputeUnavailable(str(exc), 503) from exc
        resource_class = f"p-{profile}"
        params = {**params, OPTIONS: options}
    elif os.getenv("HUB_PIPELINE_ISOLATED", "false").lower() == "true":
        params = {
            **params,
            OPTIONS: {
                "capacity": "ON_DEMAND",
                "disk_gib": 20,
                "disk_rate": 0,
                "public_ip": os.getenv("HUB_ECS_PUBLIC_IP", "DISABLED") == "ENABLED",
                "timeout_seconds": 900,
                "isolated": True,
            },
        }
    if params.get(OPTIONS, {}).get("isolated"):
        from infra.enterprise import checked_url

        try:
            origin = checked_url(os.getenv("HUB_PIPELINE_ORIGIN", ""))
            if (
                origin.path not in {"", "/"}
                or origin.query
                or len(os.getenv("HUB_PIPELINE_SIGNING_KEY", "")) < 32
            ):
                raise ValueError(
                    "Configure the isolated Data Pipeline origin and signing key"
                )
        except ValueError as exc:
            raise ComputeUnavailable(str(exc), 503) from exc
    await hold_compute_lock(db)
    if params.get("auto_publish"):
        from infra.history_maintenance import pending_publication

        if (await db.execute(pending_publication().limit(1))).first():
            raise ComputeUnavailable(
                "A history catalogue is still being published.", 409
            )
    if not operator:
        since = utc_now() - timedelta(hours=24)
        recent = (
            await db.scalars(
                select(CloudComputeJob).where(
                    CloudComputeJob.user_id == user_id,
                    CloudComputeJob.task_name == TASK_NAME,
                    CloudComputeJob.created_at >= since,
                )
            )
        ).all()
        for job in recent:
            if job.state != CLOSED and job.request == params:
                return job.task_id
        if len(recent) >= 2:
            raise ComputeUnavailable(
                "You can request up to two cloud history downloads per 24 hours."
            )
    return await reserve_job(
        db,
        user_id,
        params,
        9 if operator else 0,
        task_type="data_pipeline",
        resource_class=resource_class,
        task_name=TASK_NAME,
    )


ARCHIVE_RETRY_DELAY = timedelta(days=3)
ARCHIVE_RETRY_LOOKBACK = timedelta(days=90)
MAX_PREVIOUS_ARCHIVE_JOBS = 192


async def archive_retry_state(db, now):
    """Use the immutable outcomes of admitted jobs, not the public catalogue."""
    rows = (
        await db.execute(
            select(Task.completed_at, Task.results)
            .join(CloudComputeJob, CloudComputeJob.task_id == Task.task_id)
            .where(
                CloudComputeJob.task_name == TASK_NAME,
                Task.completed_at >= now - ARCHIVE_RETRY_LOOKBACK,
                Task.status.in_(("COMPLETED", "SUCCESS")),
                Task.results["publication"].as_string().in_(("active", "deferred")),
                CloudComputeJob.request[ALLOW_ARCHIVE_GAPS].as_boolean().is_(True),
            )
            .order_by(Task.completed_at.desc())
            .limit(MAX_PREVIOUS_ARCHIVE_JOBS)
        )
    ).all()
    last_missing, attempts = {}, {}
    for completed, result in rows:
        if completed.tzinfo is None:
            completed = completed.replace(tzinfo=now.tzinfo)
        for path in (result or {}).get(ARCHIVE_GAPS, {}):
            last_missing.setdefault(path, completed)
            attempts[path] = min(attempts.get(path, 0) + 1, 5)
    cooldown = {
        path
        for path, completed in last_missing.items()
        if completed
        + min(ARCHIVE_RETRY_DELAY * (2 ** (attempts[path] - 1)), timedelta(days=30))
        > now
    }
    return {"cooldown": cooldown, "retries": set(last_missing) - cooldown}
