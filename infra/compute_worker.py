"""Single-use executor for research workloads."""

import asyncio
from contextlib import suppress
import json
import logging
import os

from sqlalchemy import select, update

from api.cloud_compute import claim_execution, utc_now
from api.database import AsyncSessionLocal
from api.models import CloudComputeJob, Task
from bot_module.cloud_artifacts import OBJECT_RESULT_MARKER
from infra.compute_context import cloud_task_id

logger = logging.getLogger(__name__)
OFFLOADABLE_RESULTS = {"run_portfolio_backtest_task", "run_optimization_task"}
MAX_INLINE_RESULT_BYTES = 4 * 1024**2


def inline_result_fits(value):
    from api.crud import _sanitize_json_payload

    size = 0
    for chunk in json.JSONEncoder(allow_nan=False).iterencode(
        _sanitize_json_payload(value)
    ):
        size += len(chunk.encode())
        if size > MAX_INLINE_RESULT_BYTES:
            return False
    return True


class Progress:
    def __init__(self, task_id, backend):
        self.task_id = task_id
        self.backend = backend

    def update_state(self, *, state, meta):
        try:
            self.backend.store_result(self.task_id, meta, state)
        except Exception:
            logger.warning("Could not publish cloud progress for %s", self.task_id)


def execute_registered(celery_app, name, task_id, params, user_id):
    from api.cloud_compute import WORKLOADS
    from infra.history_pipeline import TASK_NAME as PIPELINE_TASK, stage_history

    if name not in WORKLOADS:
        raise ValueError("Unrecognized cloud workload")
    if name == PIPELINE_TASK:
        reporter = Progress(task_id, celery_app.backend)
        return stage_history(
            task_id,
            params,
            lambda progress, message: reporter.update_state(
                state="PROGRESS", meta={"progress": progress, "message": message}
            ),
        )
    args = [params, user_id]
    if name in {
        "run_genetic_search_task",
        "tasks.generate_dataset",
        "tasks.train_model",
    }:
        args[0] = params["run_id"]
    elif name == "run_simulation_inspector_task":
        args = [params]
    return celery_app.tasks[name].apply(args=args, task_id=task_id, throw=True).result


async def persist_result(task_id, user_id, results, error, *, artifact=None):
    from api import crud

    async with AsyncSessionLocal() as db:
        job = await db.scalar(
            select(CloudComputeJob)
            .where(
                CloudComputeJob.task_id == task_id,
                CloudComputeJob.user_id == user_id,
            )
            .with_for_update()
        )
        if job is None:
            return False
        task = await db.scalar(
            select(Task)
            .where(Task.task_id == task_id, Task.user_id == user_id)
            .with_for_update()
        )
        if not task or task.status in {"FAILURE", "FAILED", "REVOKED"}:
            return False
        completed = task.status in {"SUCCESS", "COMPLETED"}
        if completed and (error or not artifact):
            return error is None
        if job.cancel_requested:
            if not completed:
                task.status = "REVOKED"
                task.error_message = "Cloud job was cancelled."
                task.completed_at = utc_now()
                await db.commit()
            return False
        clean = crud._sanitize_json_payload(results) if results is not None else None
        if artifact and (not completed or task.results == clean):
            summary = {OBJECT_RESULT_MARKER: True}
            if isinstance(clean, dict) and isinstance(
                clean.get("portfolio_kpis"), dict
            ):
                summary["portfolio_kpis"] = {
                    key: value
                    for key, value in clean["portfolio_kpis"].items()
                    if isinstance(value, (int, float))
                }
            job.result_artifact = artifact
            task.results = summary
        elif not completed:
            task.results = clean
        if not completed:
            task.status = "FAILED" if error else "COMPLETED"
            task.error_message = error
            task.completed_at = utc_now()
        await db.commit()
        return True


async def archive_result(task_id, user_id, result):
    from bot_module.cloud_artifacts import archive_result as upload_result

    try:
        reference = await asyncio.to_thread(upload_result, result, user_id, task_id)
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(CloudComputeJob)
                .where(
                    CloudComputeJob.task_id == task_id,
                    CloudComputeJob.user_id == user_id,
                )
                .values(result_artifact=reference)
            )
            await db.commit()
    except Exception:
        logger.warning("Could not archive cloud job result %s", task_id, exc_info=True)


async def offload_result(task_id, user_id, name, result, *, needs_archive=False):
    if name not in OFFLOADABLE_RESULTS or not os.getenv("CLOUD_ARTIFACT_BUCKET"):
        return None
    from bot_module.cloud_artifacts import archive_result as upload_result

    try:
        minimum_mib = (
            0 if needs_archive else int(os.getenv("CLOUD_RESULT_OFFLOAD_MIB", "0"))
        )
        if not needs_archive and not 1 <= minimum_mib <= 128:
            return None
        return await asyncio.to_thread(
            upload_result, result, user_id, task_id, minimum_bytes=minimum_mib * 1024**2
        )
    except Exception as exc:
        logger.warning(
            "Cloud result offload failed for %s (%s)", task_id, type(exc).__name__
        )
        return None


async def heartbeat(task_id):
    while True:
        await asyncio.sleep(15)
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(CloudComputeJob)
                    .where(CloudComputeJob.task_id == task_id)
                    .values(heartbeat_at=utc_now())
                )
                await db.commit()
        except Exception:
            logger.warning("Could not save heartbeat for %s", task_id)


async def run(task_id, execution_ref=None):
    async with AsyncSessionLocal() as db:
        job = await claim_execution(db, task_id, execution_ref)
        if job is None:
            return
        user_id, params, name = job.user_id, job.request, job.task_name
        expected_history = (job.launch_config or {}).get("historyVersion")
        await db.commit()

    pulse = asyncio.create_task(heartbeat(task_id))
    token = cloud_task_id.set(task_id)
    try:
        from tasks import _async_backtest_logic, celery_app

        reporter = Progress(task_id, celery_app.backend)
        reporter.update_state(state="STARTED", meta={})
        try:
            if expected_history and expected_history != os.getenv(
                "CLOUD_HISTORY_VERSION"
            ):
                raise ValueError(
                    "Worker history version does not match the queued task."
                )
            artifact = None
            if name == "tasks.run_ai_workflow":
                from api.ai_workflows import run_workflow

                result = await run_workflow(task_id, params, user_id)
            elif name:
                result = await asyncio.to_thread(
                    execute_registered, celery_app, name, task_id, params, user_id
                )
                needs_archive = name in OFFLOADABLE_RESULTS and not inline_result_fits(
                    result
                )
                artifact = await offload_result(
                    task_id, user_id, name, result, needs_archive=needs_archive
                )
                if needs_archive and not artifact:
                    raise ValueError(
                        "Result is too large for inline storage and the archive is unavailable."
                    )
                if not await persist_result(
                    task_id, user_id, result, None, artifact=artifact
                ):
                    return
            else:
                result = await _async_backtest_logic(
                    reporter, task_id, params, user_id, cloud_job=True
                )
            if os.getenv("CLOUD_ARTIFACT_BUCKET") and not artifact:
                await archive_result(task_id, user_id, result)
            reporter.update_state(state="SUCCESS", meta={} if artifact else result)
        except Exception as exc:
            # Leave the dispatcher responsible for terminalizing interrupted work.
            if name and not await persist_result(
                task_id, user_id, None, str(exc)[:2000] or "Cloud workload failed."
            ):
                raise
            reporter.update_state(state="FAILURE", meta=exc)
            raise
    finally:
        cloud_task_id.reset(token)
        pulse.cancel()
        with suppress(asyncio.CancelledError):
            await pulse
