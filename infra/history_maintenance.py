"""Publish verified history candidates from the dispatcher."""

import asyncio
import logging
import os

from sqlalchemy import select

from api import models
from api.cloud_compute import CLOSED
from api.database import AsyncSessionLocal
from infra.aws.history_promotion import publish_and_activate
from infra.aws.storage import S3ObjectStore
from infra.history_incremental import ALLOW_ARCHIVE_GAPS
from infra.history_pipeline import TASK_NAME, staging_bucket
from infra.pipeline_execution import OPTIONS, UPLOADS

logger = logging.getLogger(__name__)


def pending_publication():
    task, job = models.Task, models.CloudComputeJob
    return (
        select(task, job)
        .join(job, job.task_id == task.task_id)
        .where(
            task.results["publication"].as_string() == "pending",
            task.status.in_(("COMPLETED", "SUCCESS")),
            job.task_name == TASK_NAME,
        )
        .order_by(task.completed_at)
    )


async def publish_pending():
    async with AsyncSessionLocal() as db:
        pending = (
            await db.execute(
                pending_publication()
                .where(models.CloudComputeJob.state == CLOSED)
                .with_for_update(of=models.Task, skip_locked=True)
                .limit(1)
            )
        ).first()
        if not pending:
            return
        task, job = pending
        partial = job.request.get(ALLOW_ARCHIVE_GAPS) is True
        expected_request = (
            {
                key: value
                for key, value in job.request.items()
                if key not in {OPTIONS, UPLOADS}
            }
            if partial
            else None
        )
        try:
            version = await asyncio.to_thread(
                publish_and_activate,
                S3ObjectStore().client,
                os.environ["HUB_HISTORY_PUBLISH_ACCOUNT"],
                staging_bucket(),
                os.environ["CLOUD_HISTORY_BUCKET"],
                os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/"),
                job.request["base_version"],
                task.task_id,
                **({"expected_request": expected_request} if partial else {}),
            )
        except ValueError as exc:
            task.results = {
                **task.results,
                "publication": "failed",
                "publication_error": str(exc),
            }
        else:
            task.results = {
                **task.results,
                "publication": "deferred"
                if partial and not task.results["objects"]
                else "active",
                "history_version": version,
            }
        await db.commit()


async def run_history_maintenance():
    while True:
        try:
            await publish_pending()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("History maintenance will retry (%s)", type(exc).__name__)
        await asyncio.sleep(60)
