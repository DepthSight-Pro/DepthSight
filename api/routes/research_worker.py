"""The job capability is the only Hub credential of a research execution."""

import asyncio
from contextlib import aclosing
import os
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from pydantic import Field, ValidationError

from api.cloud_compute import ComputeUnavailable, utc_now
from api.database import get_db
from api.job_capabilities import (
    lock_worker_job,
    reserve_object_grant,
    seconds_until_deadline,
)
from api.research_jobs import (
    BACKTESTS,
    SNAPSHOT,
    UPLOADS,
    import_backtest,
    import_product,
    load_result,
    output_limit,
    signed_read,
    signed_write,
    snapshot_job,
    workload,
)
from infra.job_capability import accepts_job_token
from infra.research_execution import PURPOSE, admitted
from infra.research_protocol import WireModel

router = APIRouter(prefix=f"/api/internal/v1/{PURPOSE}", include_in_schema=False)
MAX_COMMAND_BYTES = 256 * 1024


class Command(WireModel):
    ref: str = Field(max_length=256)
    key: str = Field(default="", max_length=300)
    size: int = Field(default=0, ge=0, le=2 * 1024**3)
    meta: dict[str, Any] = Field(default_factory=dict)


@router.post("/{task_id}/{operation}")
async def research_command(
    task_id: str,
    operation: str,
    request: Request,
    authorization: str = Header(default=""),
    db=Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    if not accepts_job_token(
        PURPOSE, task_id, os.getenv("HUB_RESEARCH_SIGNING_KEY", ""), authorization
    ):
        raise HTTPException(403, "Invalid research job capability")
    if operation not in {
        "claim",
        "heartbeat",
        "progress",
        "read",
        "write",
        "complete",
        "fail",
        "ai",
        "trial",
    }:
        raise HTTPException(404)
    limit = 12 * 1024**2 if operation == "ai" else MAX_COMMAND_BYTES
    data = bytearray()
    async with aclosing(request.stream()) as chunks:
        async for chunk in chunks:
            if len(chunk) + len(data) > limit:
                raise HTTPException(413, "Job command is too large")
            data.extend(chunk)
    try:
        command = Command.model_validate_json(data)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid research job command") from exc
    now = utc_now()
    job, task = await lock_worker_job(
        db,
        task_id,
        command.ref,
        workload=None,
        admitted=admitted,
        now=now,
        allow_completed=operation == "complete",
    )
    if task.status in {"COMPLETED", "SUCCESS"}:
        if operation == "complete":
            return {"accepted": True}
        raise HTTPException(409, "Job is terminal")
    reply = {"accepted": True}
    if operation == "claim":
        if job.claimed_at is None:
            snapshot = await snapshot_job(db, job)
            job.claimed_at = now
            job.request = {**job.request, SNAPSHOT: snapshot}
            task.status = "RUNNING"
        snapshot = job.request[SNAPSHOT]
        reply = {**snapshot, "inputs": sorted(snapshot["inputs"])}
    elif not job.claimed_at or SNAPSHOT not in job.request:
        raise HTTPException(409, "The execution must claim the job first")
    elif operation == "trial":
        from api.research_jobs import admit_trial

        try:
            reply = await admit_trial(job, command.meta)
        except ValidationError as exc:
            raise HTTPException(422, "Invalid Autopilot trial parameters") from exc
    elif operation == "ai":
        from api.research_ai import reserve_ai_step, run_ai_step, write_ai_state

        try:
            if command.key in {"memory-write", "rules"}:
                reply = {
                    "result": await asyncio.wait_for(
                        write_ai_state(db, job, command.key, command.meta),
                        timeout=min(
                            80, seconds_until_deadline(job.deadline, utc_now())
                        ),
                    )
                }
            else:
                user_id, remaining, snapshot = await reserve_ai_step(
                    db, job, command.key, snapshot_key=SNAPSHOT
                )
                return {
                    "result": await asyncio.wait_for(
                        run_ai_step(command.key, command.meta, user_id, snapshot),
                        timeout=min(120, remaining),
                    )
                }
        except ValidationError as exc:
            raise HTTPException(422, "Invalid research AI step") from exc
        except TimeoutError as exc:
            raise HTTPException(504, "Research AI step timed out") from exc
    elif operation == "read":
        reply = {"url": await asyncio.to_thread(signed_read, job, command.key, now)}
    elif operation == "write":
        if not 0 < command.size <= output_limit(job, command.key):
            raise HTTPException(413, "Job object exceeds its size limit")
        grants = reserve_object_grant(
            job.request.get(UPLOADS, {}),
            command.key,
            command.size,
            max_objects=6,
            max_bytes=5 * 1024**3,
        )
        job.request = {**job.request, UPLOADS: grants}
        reply = {
            "url": await asyncio.to_thread(
                signed_write, job, command.key, command.size, now
            )
        }
    elif operation == "progress":
        from api.research_jobs import record_progress

        await record_progress(db, job, task, command.meta)
    elif operation == "fail":
        task.status, task.completed_at = "FAILED", now
        # Provider and filesystem exceptions may contain sensitive URLs.
        task.error_message = "Isolated cloud execution failed."
    elif operation == "complete":
        try:
            result = await asyncio.to_thread(load_result, job)
            if workload(job) in BACKTESTS:
                task.results = await import_backtest(db, job, result, now)
            else:
                task.results = await import_product(db, job, result, now)
        except ComputeUnavailable as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except (ValidationError, ValueError) as exc:
            raise HTTPException(422, "Research result failed validation") from exc
        task.status, task.completed_at = "COMPLETED", now
    job.heartbeat_at = utc_now()
    await db.commit()
    if operation == "complete" and background_tasks is not None:
        from api.backtest_research_state import notify_research_run

        for item in db.info.pop("research_notifications", []):
            background_tasks.add_task(notify_research_run, *item)
    return reply
