"""Hub-side locking and object grants shared by isolated worker APIs."""

from datetime import timezone

from fastapi import HTTPException
from sqlalchemy import select

from api import models
from api.cloud_compute import ATTACHED


def seconds_until_deadline(deadline, now):
    if deadline is None:
        return 0
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return (deadline - now).total_seconds()


async def lock_worker_job(
    db, task_id, execution_ref, *, workload, admitted, now, allow_completed=False
):
    query = select(models.CloudComputeJob).where(
        models.CloudComputeJob.task_id == task_id
    )
    if workload is not None:
        query = query.where(models.CloudComputeJob.task_name == workload)
    job = await db.scalar(query.with_for_update())
    if job is None or not execution_ref or job.execution_ref != execution_ref:
        raise HTTPException(409, "This execution cannot write job state")
    active = (
        admitted(job)
        and not job.cancel_requested
        and job.state == ATTACHED
        and seconds_until_deadline(job.deadline, now) > 0
    )
    if not active and not allow_completed:
        raise HTTPException(409, "This execution cannot write job state")
    task = await db.scalar(
        select(models.Task)
        .where(models.Task.task_id == task_id, models.Task.user_id == job.user_id)
        .with_for_update()
    )
    if task is None or task.status in {"FAILURE", "FAILED", "REVOKED"}:
        raise HTTPException(409, "Job is terminal")
    if not active and task.status not in {"COMPLETED", "SUCCESS"}:
        raise HTTPException(409, "This execution cannot write job state")
    return job, task


def reserve_object_grant(uploads, key, size, *, max_objects, max_bytes):
    if key in uploads and size != uploads[key]:
        raise HTTPException(409, "The object size is already bound to the job grant")
    grants = {**uploads, key: size}
    if len(grants) > max_objects or sum(grants.values()) > max_bytes:
        raise HTTPException(413, "The job exceeded its upload allowance")
    return grants


def object_grant_ttl(deadline, now, *, maximum_seconds):
    ttl = min(maximum_seconds, int(seconds_until_deadline(deadline, now)))
    if ttl < 1:
        raise HTTPException(409, "Job object capability has expired")
    return ttl
