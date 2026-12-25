from fastapi import HTTPException

from api.cloud_compute import ComputeUnavailable, submit_workload, uses_cloud_compute


async def queue_cloud_workload(
    db, user, redis_client, name, params, priority=9, **options
):
    """Return a durable task ID in cloud mode, or leave dispatch to the caller."""
    try:
        if uses_cloud_compute():
            return await submit_workload(
                db, user, redis_client, name, params, priority, **options
            )
    except ComputeUnavailable as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return None
